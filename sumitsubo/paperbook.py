"""A PDF of running text (a paper, a report, an article) as a book for the reader.

The text is taken from the PDF the way the cards take it (PDFium's lines, gathered into
paragraphs by where they sit), and set again as an EPUB that the reader lays out for its own
screen. What cannot be set again is cut out of the page as a picture and put where it stood:
figures, tables drawn with rules, equations on lines of their own, and paragraphs whose characters
the PDF does not name. Headings become chapters.

It is made from the layout, without a model of the page, so it is sometimes wrong. `make` returns
what it did (pictures cut, lines left inside pictures) for the source's page to show.
"""
from __future__ import annotations

import html
import io
import re
import uuid
import zipfile
from pathlib import Path

from . import ingest, ocr, pagebook

JA = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
MATH = re.compile(r"[=＝≈≃≒≠≤≥≦≧<>∝∑∫∏√∂∇±×÷·∞∈∀∃→⇒^_|]|[\u0370-\u03ff]|[\U0001d400-\U0001d7ff]")
UNNAMED = re.compile(r"[\ue000-\uf8ff\ufffd]")              # characters the PDF gives no name for
# "図 1　…", "Table 2: …"; not a sentence that begins by naming a figure ("図 1 は…")
CAPTION = re.compile(r"^\s*(?:図|表|写真|Fig(?:ure|\.)?|Table|Photo)\s*[\d０-９]+(?:[-‐.．][\d０-９]+)?(?![\s\u3000]*[はがをにでのもと、,やへ（(])", re.I)
MARKED = re.compile(r"^\s*(?:[＜〈《【［■□●◆◇▼▶○◎].{1,38}|.{1,38}[＞〉》】］])\s*$")       # a small heading set off by marks, in the body's own type
NUMBERED = re.compile(r"^\s*(?:[\d０-９]+(?:[.．][\d０-９]+)*[.．]?|第[\d０-９一二三四五六七八九十]+[章節]|[IVX]+\.)[\s\u3000]+\S")
REFERENCES = re.compile(r"^\s*(?:[\d０-９.．]*\s*)?(?:参考文献|引用文献|文献|参照文献|References?|REFERENCES|Bibliography)\s*$")
END = ocr._END                                              # noqa: SLF001

CSS = """@charset "UTF-8";
body { line-height: 1.7; }
p { margin: 0; text-indent: 1em; }
h1, h2, h3 { font-weight: bold; text-indent: 0; margin: 1em 0 0.4em 0; }
h1 { font-size: 1.4em; } h2 { font-size: 1.2em; } h3 { font-size: 1em; }
.author, .cap, .ref, .note { text-indent: 0; }
.cap { font-size: 0.85em; margin: 0.2em 0 0.8em 0; }
.ref { font-size: 0.85em; margin: 0 0 0.4em 0; }
.note { font-size: 0.8em; margin-top: 2em; }
.fig { text-indent: 0; text-align: center; margin: 0.6em 0 0.2em 0; }
.fig img { max-width: 100%; height: auto; }
html.vrtl { writing-mode: vertical-rl; -epub-writing-mode: vertical-rl; -webkit-writing-mode: vertical-rl; }
"""


# Characters a reader's Japanese font seldom has, as ones it has: numbers in black circles (the
# marks of a figure's parts), the micro sign.
PLAIN = {**{0x2776 + i: f"({i + 1})" for i in range(10)}, **{0x2780 + i: f"({i + 1})" for i in range(10)},
         **{0x278A + i: f"({i + 1})" for i in range(10)}, 0x00B5: "\u03bc", 0x2012: "-", 0x2011: "-"}


def _x(s: str) -> str:
    return html.escape(s.translate(PLAIN), quote=False)


def _overlap(a, b, pad: float = 0.0) -> bool:
    return a[0] - pad < b[2] and b[0] - pad < a[2] and a[1] - pad < b[3] and b[1] - pad < a[3]


def _union(a, b):
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _groups(boxes: list, pad: float) -> list[list]:
    """Boxes gathered into groups that touch (within pad), each a list of its boxes."""
    parent = list(range(len(boxes)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    order = sorted(range(len(boxes)), key=lambda i: boxes[i][0])
    for a, i in enumerate(order):
        for j in order[a + 1:]:
            if boxes[j][0] - pad >= boxes[i][2]:
                break
            if _overlap(boxes[i], boxes[j], pad):
                parent[root(i)] = root(j)
    out: dict = {}
    for i, b in enumerate(boxes):
        out.setdefault(root(i), []).append(b)
    return list(out.values())


def _box(group: list):
    return (min(b[0] for b in group), min(b[1] for b in group), max(b[2] for b in group), max(b[3] for b in group))


def _drawn(page, width: float, height: float) -> tuple[list, list, list]:
    """What a page has besides text: the boxes of its pictures, of what is drawn with fills and
    strokes, and of its rules. A fill behind the whole page or a column is left out."""
    import pypdfium2.raw as raw  # noqa: PLC0415
    images, paths, rules = [], set(), set()
    try:
        objects = list(page.get_objects(max_depth=4))
    except Exception:  # noqa: BLE001 - a page PDFium cannot list is a page without pictures
        objects = []
    for o in objects:
        if o.type not in (raw.FPDF_PAGEOBJ_IMAGE, raw.FPDF_PAGEOBJ_PATH, raw.FPDF_PAGEOBJ_SHADING):
            continue
        try:
            l, b, r, t = o.get_bounds()
        except Exception:  # noqa: BLE001
            continue
        box = (max(0.0, l), max(0.0, b), min(width, r), min(height, t))
        w, h = box[2] - box[0], box[3] - box[1]
        if w <= 0 or h <= 0:
            continue
        if o.type == raw.FPDF_PAGEOBJ_IMAGE:
            if w >= 20 and h >= 20 and w * h < 0.8 * width * height:      # the whole page as one picture is a scan, not a figure
                images.append(box)
        elif w * h < 0.15 * width * height:
            key = tuple(float(round(v)) for v in box)
            (rules if min(w, h) < 2.5 else paths).add(key)
    if len(paths) > 1500:                      # a plot of thousands of strokes: gathered on a coarse grid first
        paths = {(x // 12 * 12, y // 12 * 12, -(-r // 12) * 12, -(-t // 12) * 12) for x, y, r, t in paths}
    return images, sorted(paths), sorted(rules)


def _body_lines(lines: list[dict], box) -> int:
    """How many lines of running text a box would take in."""
    return sum(1 for ln in lines if ln["n"] >= 15 and JA.search(ln["text"])
               and box[0] - 2 <= (ln["left"] + ln["right"]) / 2 <= box[2] + 2 and box[1] - 2 <= (ln["top"] + ln["foot"]) / 2 <= box[3] + 2)


def _figures(images: list, paths: list, rules: list, lines: list[dict], height: float) -> list:
    """The drawings of a page as boxes: strokes and fills that touch, and tables ruled across.
    A group that would take in running text is gathered again more tightly, and given up if it
    still does: a frame around a passage, or an underline, is not a figure."""
    out = []

    def keep(group, strict):
        box = _box(group)
        if len(group) < 3 or box[2] - box[0] < 30 or box[3] - box[1] < 18:
            return
        if _body_lines(lines, box) >= 4:
            if not strict:
                for sub in _groups(group, 1.0):
                    keep(sub, True)
            return
        out.append(box)
    for group in _groups(paths + rules, 5.0):
        keep(group, False)
    # A table drawn with rules across only: three or more of one width. A rule drawn cell by
    # cell is first put together again.
    rows: dict = {}
    for l, b, r, t in rules:
        if t - b < 2.5 and r - l > 8:
            rows.setdefault(round(b / 1.5), []).append((l, b, r, t))
    whole = []
    for parts in rows.values():
        parts.sort()
        cur = list(parts[0])
        for l, b, r, t in parts[1:]:
            if l - cur[2] < 6:
                cur[2], cur[3] = max(cur[2], r), max(cur[3], t)
            else:
                whole.append(tuple(cur))
                cur = [l, b, r, t]
        whole.append(tuple(cur))
    by_span: dict = {}
    for l, b, r, t in whole:
        if r - l > 60:
            by_span.setdefault((round(l / 4), round(r / 4)), []).append((l, b, r, t))
    for same in by_span.values():
        ys = sorted({round(b) for _, b, _, _ in same})
        if len(ys) >= 3 and ys[-1] - ys[0] < 0.7 * height:
            out.append((min(x[0] for x in same), ys[0] - 2.0, max(x[2] for x in same), ys[-1] + 3.0))
    return out


def _regions(images: list, drawn: list, furniture: set) -> list:
    """The parts of a page to cut out as pictures: its images and drawings, joined where they
    overlap. Two that only stand near each other stay two: joined, their box would take in the
    text beside them."""
    area = lambda b: (b[2] - b[0]) * (b[3] - b[1])     # noqa: E731
    boxes = images + [d for d in drawn if (round(d[1] / 3), round(d[3] / 3)) not in furniture]
    again = True
    while again:
        again = False
        for i, a in enumerate(boxes):
            for j in range(i + 1, len(boxes)):
                u = _union(a, boxes[j])
                if _overlap(a, boxes[j], 4.0) and area(u) <= 1.25 * (area(a) + area(boxes[j])):
                    boxes[i] = u
                    del boxes[j]
                    again = True
                    break
            if again:
                break
    return boxes


def _reading(items: list, em: float) -> list:
    """Boxes (left, bottom, right, top, what) in reading order for a page written across: cut
    into columns where a gap runs down the whole of them, else into bands where a gap runs across,
    and so on inside each part. The order of the PDF's own content is often another: a heading
    block last, a caption anywhere."""
    if len(items) <= 1:
        return list(items)

    def gaps(lo, hi):                          # the open stretches of a projection, widest first
        spans = sorted((b[lo], b[hi]) for b in items)
        out, end = [], spans[0][1]
        for a, z in spans[1:]:
            if a > end:
                out.append((a - end, end, a))
            end = max(end, z)
        return sorted(out, reverse=True)
    left, right = min(b[0] for b in items), max(b[2] for b in items)
    for width, a, z in gaps(0, 2):
        if width < 1.2 * em:
            break
        one, two = [b for b in items if b[2] <= a], [b for b in items if b[0] >= z]
        if len(one) >= 2 and len(two) >= 2 and min(a - left, right - z) >= 0.15 * (right - left):
            return _reading(one, em) + _reading(two, em)
    for width, a, z in gaps(1, 3):
        if width < 0.6 * em:
            break
        return _reading([b for b in items if b[1] >= z], em) + _reading([b for b in items if b[3] <= a], em)
    return sorted(items, key=lambda b: (-round((b[1] + b[3]) / 2 / (0.6 * em)), b[0]))


def _order(lines: list[dict], regions: list) -> list:
    """The page's lines and pictures in reading order, each caption after its picture."""
    def across(ln, box):
        return min(ln["right"], box[2]) - max(ln["left"], box[0]) > 0.3 * min(ln["right"] - ln["left"], box[2] - box[0])
    long = [ln for ln in lines if ln["n"] >= 4]
    upright = bool(long) and sum(ln["top"] - ln["foot"] > 2 * (ln["right"] - ln["left"]) for ln in long) * 2 > len(long)
    if not upright:
        heights = sorted(ln["top"] - ln["bottom"] for ln in lines) or [10.0]
        items = [(ln["left"], ln["foot"], ln["right"], ln["top"], ln) for ln in lines] + [(b[0], b[1], b[2], b[3], b) for b in regions]
        return _captions([x[4] for x in _reading(items, heights[len(heights) // 2] or 10.0)], regions, across)
    seq: list = list(lines)                    # written downwards: the PDF's own order, each picture before the first line under it
    for box in sorted(regions, key=lambda b: (-b[3], b[0])):
        at = next((i for i, x in enumerate(seq) if isinstance(x, dict) and across(x, box) and x["top"] <= box[1] + 2), None)
        if at is None:
            above = [i for i, x in enumerate(seq) if isinstance(x, dict) and across(x, box)]
            at = above[-1] + 1 if above else len(seq)
        seq.insert(at, box)
    return seq


def _captions(seq: list, regions: list, across) -> list:
    # A caption is often last in the page's own order: it is brought to its picture.
    for box in regions:
        em = None
        for ln in [x for x in seq if isinstance(x, dict)]:
            h = ln["top"] - ln["bottom"]
            near = (0 <= box[1] - ln["top"] < 3.5 * h or 0 <= ln["foot"] - box[3] < 2.5 * h) and across(ln, box)
            if near and CAPTION.match(ln["text"]) and not ln.get("cap"):
                em = h
                first = seq.index(ln)
                group = [ln]
                for nxt in seq[first + 1:first + 4]:      # its further lines: right under it, from the same edge
                    if (isinstance(nxt, dict) and 0 < group[-1]["bottom"] - nxt["bottom"] < 2.2 * em and abs((nxt["top"] - nxt["bottom"]) - em) < 0.1 * em
                            and not nxt["text"].startswith("\u3000") and group[-1]["text"].strip()[-1:] not in "。．" and across(nxt, box)):
                        group.append(nxt)
                    else:
                        break
                for g in group:
                    g["cap"] = True
                    seq.remove(g)
                at = seq.index(box) + 1
                seq[at:at] = [dict(g) for g in group[:1]] + group[1:]
                seq[at]["cap_start"] = True
                break
    return seq


def _crop(image, scale: float, height: float, box, fit: tuple[int, int], pad: float = 3.0) -> tuple[bytes, bool]:
    """A part of the rendered page as a grey JPEG sized for the reader's screen. Returns it and
    whether it was made for a page of its own.

    The reader sets a picture narrower than nine tenths of its page in the text, upright; a wider
    one gets a page to itself and, when it is wider than tall, is turned to fill it. So a picture
    is made to go in the text unless it is wide and its lettering would be too small there: then
    it is made large, for the reader to turn."""
    from PIL import Image  # noqa: PLC0415
    l, b, r, t = box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad
    part = image.crop((max(0, int(l * scale)), max(0, int((height - t) * scale)), min(image.width, int(r * scale)), min(image.height, int((height - b) * scale))))
    w, h = max(1.0, r - l), max(1.0, t - b)
    inline = min(0.8 * fit[0] / w, 0.8 * fit[1] / h, 2.4)   # screen pixels a point: 2.4 is about the size of the reader's own type
    own = min((fit[1] - 70) / w, (fit[0] - 30) / h, 2.4)
    page = w > 1.2 * h and h >= 0.3 * w and inline < 1.5 and own > 1.3 * inline and own * w >= 0.95 * fit[0]
    k = own if page else inline
    part = part.resize((max(1, round(w * k)), max(1, round(h * k))), Image.LANCZOS)
    out = io.BytesIO()
    part.convert("L").save(out, "JPEG", quality=82, progressive=False)
    return out.getvalue(), page


def read(pdf: Path, skip: set[int] = frozenset(), fit: tuple[int, int] = pagebook.SCREENS[pagebook.DEFAULT_SCREEN][1]) -> dict:
    """The PDF as blocks in reading order: {kind: h|p|cap|ref|img, text, level, name}, with the
    pictures cut, and what was done."""
    import pypdfium2  # noqa: PLC0415
    doc = pypdfium2.PdfDocument(str(pdf))
    pages = []
    try:
        for i in range(len(doc)):
            page = doc[i]
            width, height = page.get_size()
            lines = [] if i + 1 in skip else ingest.pdf_body(ingest._pdf_lines(page.get_textpage(), apart=3.0))   # noqa: SLF001
            images, paths, rules = ([], [], []) if i + 1 in skip else _drawn(page, width, height)
            pages.append(dict(n=i + 1, width=width, height=height, lines=lines, images=images, paths=paths, rules=rules))
        # What repeats page after page is the page's furniture: a running head as text, or drawn.
        bare = lambda s: re.sub(r"[\d\s]", "", s)       # noqa: E731
        seen: dict = {}
        strips: dict = {}
        for pg in pages:
            for key in {bare(ln["text"]) for ln in pg["lines"]}:
                seen[key] = seen.get(key, 0) + 1
        often = max(3, (len(pages) + 1) // 2)
        for pg in pages:
            pg["lines"] = [ln for ln in pg["lines"] if seen[bare(ln["text"])] < often or not bare(ln["text"])]
            pg["drawn"] = _figures(pg["images"], pg["paths"], pg["rules"], pg["lines"], pg["height"])
            for key in {(round(d[1] / 3), round(d[3] / 3)) for d in pg["drawn"]}:
                strips[key] = strips.get(key, 0) + 1
        furniture = {k for k, n in strips.items() if n >= often}
        sizes: list = []
        for pg in pages:
            pg["regions"] = _regions(pg["images"], pg["drawn"], furniture)
            for k, box in enumerate(pg["regions"]):       # a figure's own lettering beside or under it (an axis, a legend) is part of it
                for ln in pg["lines"]:
                    h = ln["top"] - ln["bottom"]
                    text = ln["text"].strip()
                    if (ln["n"] <= 14 and not CAPTION.match(text) and not NUMBERED.match(text) and not MARKED.match(text) and text[-1:] not in END
                            and h < 0.92 * (sorted(x["top"] - x["bottom"] for x in pg["lines"])[len(pg["lines"]) // 2])
                            and (_overlap((ln["left"], ln["foot"], ln["right"], ln["top"]), box, 1.6 * h)
                                 or (box[1] <= (ln["top"] + ln["foot"]) / 2 <= box[3] and max(box[0] - ln["right"], ln["left"] - box[2]) < 30))):
                        box = _union(box, (ln["left"], ln["foot"], ln["right"], ln["top"]))
                pg["regions"][k] = box
            inside = lambda ln, pg=pg: any(b[0] - 2 <= (ln["left"] + ln["right"]) / 2 <= b[2] + 2 and b[1] - 2 <= (ln["top"] + ln["foot"]) / 2 <= b[3] + 2   # noqa: E731
                                           for b in pg["regions"])
            pg["swallowed"] = sum(1 for ln in pg["lines"] if inside(ln))
            pg["lines"] = [ln for ln in pg["lines"] if not inside(ln)]
            sizes += [round(ln["top"] - ln["bottom"], 1) for ln in pg["lines"] for _ in range(max(1, ln["n"] // 8))]
        body = sorted(sizes)[len(sizes) // 2] if sizes else 10.0

        blocks: list[dict] = []
        pictures: dict[str, bytes] = {}
        stats = dict(pages=len(pages), figures=0, equations=0, unnamed=0, turned=0, swallowed=sum(pg["swallowed"] for pg in pages), vertical=0, text=0)
        open_at = None                                     # a paragraph cut off by a picture, a column or a page

        def picture(pg, box, kind: str, rendered: list) -> None:
            if not rendered:
                scale = 3.0 if max(pg["width"], pg["height"]) < 1300 else 2.0
                rendered.append((doc[pg["n"] - 1].render(scale=scale).to_pil(), scale))
            data, turned = _crop(rendered[0][0], rendered[0][1], pg["height"], box, fit)
            name = f"p{pg['n']:03d}-{len(pictures) + 1:03d}.jpg"
            pictures[name] = data
            stats[kind] += 1
            stats["turned"] += turned
            blocks.append(dict(kind="img", name=name, page=pg["n"]))

        in_refs = False
        for pg in pages:
            rendered: list = []
            run: list = []

            def column(box, pg=pg):
                """The edges of the column a box stands in: where most of the lines around it begin and end."""
                mid = (box[0] + box[2]) / 2
                same = [ln for ln in pg["lines"] if ln["left"] <= mid <= ln["right"] and ln["n"] >= 8]
                if len(same) < 3:
                    return (box[0], box[2])
                edge = lambda vals, pick: pick(v for v in vals if round(v / 4) == max({round(x / 4) for x in vals}, key=[round(x / 4) for x in vals].count))   # noqa: E731
                return (min(box[0], edge([ln["left"] for ln in same], min)), max(box[2], edge([ln["right"] for ln in same], max)))

            def flush(pg=pg, rendered=rendered):
                nonlocal open_at, in_refs
                paras = ingest._pdf_paragraphs(run) if run else []      # noqa: SLF001
                run.clear()
                for q in paras:
                    text = ingest.tidy(q["text"])
                    if not text:
                        continue
                    stats["vertical"] += bool(q.get("vertical"))
                    stats["text"] += 1
                    ja = len(JA.findall(text)) / max(1, len(text))
                    ended = text[-1] in END or text[-1] in ".．"
                    if re.fullmatch(r"[(（][\d０-９.]+[)）]", text):
                        continue                            # an equation's number: it is in the equation's picture
                    if UNNAMED.search(text):                # its characters cannot be read: the paragraph as a picture
                        picture(pg, q["box"], "unnamed", rendered)
                        open_at = None
                        continue
                    em = q["size"] or body
                    col = column(q["box"])
                    set_in = q["box"][0] > col[0] + 1.5 * em
                    if (not q.get("vertical") and q["lines"] <= 3 and ja < 0.15 and len(text) <= 160 and MATH.search(text)
                            and (set_in or re.search(r"[(（][\d０-９.]+[)）]\s*$", text)) and not CAPTION.match(text) and not in_refs):
                        picture(pg, (col[0], q["box"][1] - 0.6 * em, col[1], q["box"][3] + 0.6 * em), "equations", rendered)
                        continue                            # the sentence around an equation goes on after it
                    if CAPTION.match(text) and len(text) <= 400:
                        blocks.append(dict(kind="cap", text=text, page=pg["n"]))
                        continue
                    heading = q["lines"] <= 2 and len(text) <= 48 and not ended and not q["indented"] and (
                        em >= body * 1.08 or NUMBERED.match(text) or REFERENCES.match(text) or (q["lines"] == 1 and MARKED.match(text)))
                    if heading:
                        in_refs = bool(REFERENCES.match(text))
                        level = 1 if em >= body * 1.45 else 2 if em >= body * 1.08 or re.match(r"^\s*[\d０-９]+[.．]?[\s\u3000]", text) else 3
                        blocks.append(dict(kind="h", text=text, level=level, page=pg["n"]))
                        open_at = None
                        continue
                    if in_refs:
                        if blocks[-1]["kind"] == "ref" and not re.match(r"\s*(?:[\[［(（]?[\d０-９]+[\]］)）.．]|[・•])", text):
                            last = blocks[-1]["text"]       # the further lines of an entry, set in under its number
                            blocks[-1]["text"] = last + (" " if last[-1].isascii() and text[0].isascii() else "") + text
                        else:
                            blocks.append(dict(kind="ref", text=text, page=pg["n"]))
                        continue
                    # One short line that neither ends a sentence nor runs to the column's edge is a
                    # label that stands in the way (a photo's legend), not the rest of the paragraph.
                    label = q["lines"] == 1 and not ended and q["box"][2] < col[1] - 1.5 * em
                    if label:
                        blocks.append(dict(kind="p", text=text, page=pg["n"]))
                        continue
                    if open_at is not None and not q["indented"] and not set_in and abs(em - blocks[open_at]["em"]) <= 0.08 * body:
                        b = blocks[open_at]                 # the other half of a paragraph that was cut off
                        b["text"] += (" " if b["text"][-1].isascii() and b["text"][-1].isalnum() and text[0].isascii() and text[0].isalnum() else "") + text
                    else:
                        blocks.append(dict(kind="p", text=text, page=pg["n"], em=em))
                        open_at = len(blocks) - 1
                    if ended or (q["lines"] > 1 and not q.get("full")):
                        open_at = None
            for item in _order(pg["lines"], pg["regions"]):
                if isinstance(item, dict):
                    if item.get("cap_start") or (run and bool(run[-1].get("cap")) != bool(item.get("cap"))):
                        flush()
                    run.append(item)
                else:
                    flush()
                    picture(pg, item, "figures", rendered)
            flush()
    finally:
        doc.close()
    return dict(blocks=blocks, pictures=pictures, stats=stats, vertical=stats["vertical"] * 2 > max(1, stats["text"]))


def make(pdf: Path, out: Path, title: str, author: str = "", skip: set[int] = frozenset(),
         fit: tuple[int, int] = pagebook.SCREENS[pagebook.DEFAULT_SCREEN][1], cover: bytes | None = None) -> dict:
    """Write the PDF as an EPUB: a chapter a top heading, pictures where they stood. Returns what
    was done: pages, chapters, paragraphs, figures, equations, unnamed, turned, swallowed."""
    got = read(pdf, skip, fit)
    blocks, vertical = got["blocks"], got["vertical"]
    if sum(1 for b in blocks if b["kind"] == "p") < 3:
        raise ValueError("This PDF has too little text of its own to set as a book. Pages as pictures will show it as it is.")
    top = min((b["level"] for b in blocks if b["kind"] == "h"), default=2)
    heads = [b for b in blocks if b["kind"] == "h"]
    if len(heads) > 1 and sum(1 for b in heads if b["level"] == top) == 1 and blocks.index(next(b for b in heads if b["level"] == top)) < 6:
        top += 1                                            # the one largest heading is the paper's title, not a chapter
    chapters: list[dict] = [dict(title="", blocks=[])]
    for b in blocks:
        if b["kind"] == "h" and b["level"] <= top and chapters[-1]["blocks"]:
            chapters.append(dict(title=b["text"], blocks=[]))
        elif b["kind"] == "h" and b["level"] <= top:
            chapters[-1]["title"] = chapters[-1]["title"] or b["text"]
        chapters[-1]["blocks"].append(b)
    uid = uuid.uuid5(uuid.NAMESPACE_URL, f"sumitsubo:paper:{title}:{pdf.name}").urn
    cls = ' class="vrtl"' if vertical else ""

    def page(body: str, name: str) -> str:
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html>\n'
                f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="ja" lang="ja"{cls}>\n'
                f'<head><meta charset="UTF-8"/><title>{_x(name)}</title><link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
                f'<body{cls}>\n{body}</body>\n</html>\n')
    files, toc = [], []
    for n, ch in enumerate(chapters, 1):
        body = ""
        for b in ch["blocks"]:
            if b["kind"] == "img":
                body += f'<p class="fig"><img src="img/{b["name"]}" alt=""/></p>\n'
            elif b["kind"] == "h":
                tag = "h1" if b["level"] < top else "h2" if b["level"] == top else "h3"
                body += f"<{tag}>{_x(b['text'])}</{tag}>\n"
            else:
                body += f'<p{"" if b["kind"] == "p" else " class=" + chr(34) + b["kind"] + chr(34)}>{_x(b["text"])}</p>\n'
        if n == len(chapters):
            body += f'<p class="note">{_x(pdf.name)} · Sumitsubo</p>\n'
        files.append((f"c{n:04d}.xhtml", page(body, ch["title"] or title)))
        toc.append((f"c{n:04d}.xhtml", ch["title"] or (title if n == 1 else f"{n}")))
    manifest = "".join(f'<item id="f{i}" href="{f}" media-type="application/xhtml+xml"/>\n' for i, (f, _) in enumerate(files))
    manifest += "".join(f'<item id="g{i}" href="img/{n}" media-type="image/jpeg"/>\n' for i, n in enumerate(got["pictures"]))
    opf = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id" xml:lang="ja">\n'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
           f'<dc:identifier id="id">{uid}</dc:identifier>\n<dc:title>{_x(title)}</dc:title>\n'
           + (f"<dc:creator>{_x(author)}</dc:creator>\n" if author else "") +
           '<dc:language>ja</dc:language>\n<meta property="dcterms:modified">2000-01-01T00:00:00Z</meta>\n</metadata>\n<manifest>\n'
           '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>\n'
           '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n'
           '<item id="css" href="style.css" media-type="text/css"/>\n' + manifest +
           f'</manifest>\n<spine toc="ncx"{" page-progression-direction=" + chr(34) + "rtl" + chr(34) if vertical else ""}>\n'
           + "".join(f'<itemref idref="f{i}"/>\n' for i in range(len(files))) + '</spine>\n</package>\n')
    nav = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html>\n'
           '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="ja" lang="ja">\n'
           f'<head><meta charset="UTF-8"/><title>{_x(title)}</title></head>\n<body>\n<nav epub:type="toc" id="toc"><h1>目次</h1>\n<ol>\n'
           + "".join(f'<li><a href="{f}">{_x(t)}</a></li>\n' for f, t in toc) + '</ol>\n</nav>\n</body>\n</html>\n')
    ncx = ('<?xml version="1.0" encoding="UTF-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
           f'<head><meta name="dtb:uid" content="{uid}"/></head>\n<docTitle><text>{_x(title)}</text></docTitle>\n<navMap>\n'
           + "".join(f'<navPoint id="n{i}" playOrder="{i}"><navLabel><text>{_x(t)}</text></navLabel><content src="{f}"/></navPoint>\n'
                     for i, (f, t) in enumerate(toc, 1)) + '</navMap>\n</ncx>\n')
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?>\n<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>\n</container>\n')
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/nav.xhtml", nav)
        z.writestr("OEBPS/toc.ncx", ncx)
        z.writestr("OEBPS/style.css", CSS)
        for f, text in files:
            z.writestr("OEBPS/" + f, text)
        for n, data in got["pictures"].items():
            z.writestr(zipfile.ZipInfo("OEBPS/img/" + n), data, zipfile.ZIP_STORED)
    if cover:
        from . import covers  # noqa: PLC0415
        covers.put(out, cover)
    return got["stats"] | dict(chapters=len(chapters), paragraphs=sum(1 for b in blocks if b["kind"] == "p"), vertical=vertical)


def preview(epub: Path, link: str) -> str:
    """The book's chapters as one HTML fragment for the browser, its pictures taken from `link`."""
    out = []
    with zipfile.ZipFile(epub) as z:
        for name in sorted(n for n in z.namelist() if re.fullmatch(r"OEBPS/c\d+\.xhtml", n)):
            m = re.search(r"<body[^>]*>(.*)</body>", z.read(name).decode("utf-8"), re.S)
            out.append(re.sub(r'src="img/([\w.-]+)"', lambda g: f'src="{link}{g.group(1)}"', m.group(1)) if m else "")
    return "\n<hr>\n".join(out)
