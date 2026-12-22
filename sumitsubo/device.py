"""The deck a Sumitsubo Reader device studies from.

One folder, `sumitsubo/deck/`, to copy to the root of the device's card (or send over Wi-Fi):

    deck.ini      key=value: format, the day it was written, the settings the device follows, and the
                  profile it was written from (the device names itself after it on the network;
                  sync refuses a card that another profile wrote)
    sources.tsv   one line per source: id, priority, title, what the device needs for "readable",
                  then its tags (separated by \x1f) and its series
    cards.tsv     one line per card, tab-separated columns:
                  0 id  1 kind (W word, K kanji, C collocation, X contrast, L listening, P say it,
                  G grammar pattern)  2 item  3 rank
                  4 first source  5 starting memory state "stability,difficulty,last day,due day" (empty: new)
                  6 occurrences "source:count,..."  7 head (word, kanji, collocation; X: the kind of contrast)
                  8 reading (X: member item ids)  9 a list, items separated by \x1f (W, C, L, P: sentences
                  "source~place~text"; K: words "word~reading~meaning"; X: members
                  "head~word~reading~meaning~role~sentence")  10 meaning, senses separated by " | "
                  11 extra (W: register; C: the hint; K: one sentence; P: other words that answer
                  the same prompt, as "成果【せいか】、結論【けつろん】")
                  12 flags: "1" when it was saved in the reader, "s" when the word is marked as one to say
                  13 about the head, parts separated by \x1f (W, L, C, P: its class, as "godan verb,
                  transitive", then its kinds, as "four-character word", then its family, as
                  "〜率: 透過率 吸収率"; K: the kanji's on readings, its kun readings, its strokes, its
                  family). A reader that does not know a part ignores it.
                  A "say it" card (P) shows a sentence with the word left out and its meaning, and
                  asks for the word. These cards come after every word card (the reader leaves one
                  for another day when its word's reading card is due, which it must have seen by
                  then), and contrast cards last. A reader from before 0.16 leaves P cards out.

    grammar/N.tsv the grammar list of source N, the most used pattern first, one a line: the pattern
                  as shown, how many times the source uses it, its register, its explanation, up
                  to two of the source's sentences (separated by \x1f, the pattern between \x01 and
                  \x02), the pattern's id, and 1 when it has a card. A source without patterns has
                  no file.
    grammar/e/ID.entry  what your own grammar dictionaries say about pattern ID, as plain text, cut
                  to a length the reader can hold. Only for patterns some source uses. (Not
                  .txt: a reader's Library lists every text file on the card as a book.)
    phrases.tsv   the set phrases of talks: a line "@", job, prompt for each job, then a line a
                  phrase: id, the phrase, how often your sources use it, 1 when it is marked as one
                  to say, a sentence of yours that uses it (marked as above).
    big2.bin      as big.bin, larger (BIG_FRONT_EM), for the front of a kanji card.
    The reader writes what you ask for there into sumitsubo/log/marks.csv (day, g or p, id, 1 or
    0: a pattern to make a card of, a phrase to say); read_marks takes it in, and marks_lines in
    deck.ini says how many of its lines the deck already answers for.
    lists.tsv     the word lists the reader's Dictionary can save a looked-up word to, one name a line
    index.bin     what the device needs to schedule, a fixed 40 bytes per card in the order of cards.tsv,
                  so that it never reads cards.tsv to find out what is due (see write_index)
    occ.bin       per card, in the same order: its occurrences, and a contrast card's member items

Plain text, one record per line, so the device can read a card without holding the deck in memory
and without a JSON parser. The firmware's reader is lib/Sumitsubo/Deck.cpp in the sumitsubo-reader
repository; the two must change together (FORMAT).

Inside a sentence, control characters mark what the device draws specially:
    \\x01 ... \\x02          the tested part (underlined; blanked on a collocation card)
    \\x03 base \\x04 reading \\x05   furigana for another word you have not learned yet
"""
import json
import time
from pathlib import Path

from . import analyze, cards, config, contrast, db, families, grammardict, memory, patterns, say

FORMAT = 3            # 2: index.bin and occ.bin (the device no longer holds every card in memory)
#                       3: the index carries where each card stands now and the order of new cards; tags and series; retention
KIND = dict(word="W", kanji="K", colloc="C", listen="L", produce="P", grammar="G")
T0, T1, R0, R1, R2, SEP = "\x01", "\x02", "\x03", "\x04", "\x05", "\x1f"


def day(ts: float | None) -> int:
    """Days since 1 January 1970 in local time: the device schedules by day."""
    if ts is None:
        return 0
    lt = time.localtime(ts)
    return int((ts + lt.tm_gmtoff) // 86400)


def _clean(s) -> str:
    return " ".join(str(s or "").replace(SEP, " ").split())


TABLE = """CREATE TABLE IF NOT EXISTS device_cards(
  guid TEXT PRIMARY KEY, item_id INT, skill TEXT, seed TEXT,    -- what each card started from on the device
  sentences TEXT);                                              -- the ids of the sentences it was last written with, in order
-- A contrast card's own memory state, from its reviews on the device.
CREATE TABLE IF NOT EXISTS contrast_memory(contrast_id INTEGER PRIMARY KEY, stability REAL, difficulty REAL, last_review REAL, due REAL);
-- Words saved in the reader's dictionary (Matcha's sentence-mining file), each taken in once.
CREATE TABLE IF NOT EXISTS saved(guid TEXT PRIMARY KEY, word TEXT, reading TEXT, sentence TEXT, book TEXT, date TEXT, taken REAL);
-- Words you asked for by saving them: their cards are introduced before all others.
CREATE TABLE IF NOT EXISTS wanted(item_id INTEGER PRIMARY KEY, ts REAL);
-- Reviews made on the device, counted by day, for the statistics page.
CREATE TABLE IF NOT EXISTS device_days(day INTEGER PRIMARY KEY, reviews INT);"""


def tables(con):
    con.executescript(TABLE)
    if "sentences" not in {r[1] for r in con.execute("PRAGMA table_info(device_cards)")}:
        con.execute("ALTER TABLE device_cards ADD COLUMN sentences TEXT")


def _seed(con, guid: str, item_id: int, skill: str) -> str:
    """A card's starting memory state on the device. Fixed the first time the card is written: the
    device rebuilds its state from this plus its own log, so a later deck must not change it."""
    kept = con.execute("SELECT seed FROM device_cards WHERE guid=?", (guid,)).fetchone()
    if kept:
        return kept["seed"]
    m = con.execute("SELECT * FROM memory WHERE item_id=? AND skill=?", (item_id, skill)).fetchone()
    seed = "" if not m or m["state"] == "new" or not m["stability"] else \
        f"{m['stability']:.3f},{(m['difficulty'] or 5.0):.3f},{day(m['last_review'])},{day(m['due'])}"
    con.execute("INSERT INTO device_cards(guid, item_id, skill, seed) VALUES(?,?,?,?)", (guid, item_id, skill, seed))
    return seed


def _sentence(con, s: dict, item_id: int) -> str:
    """source~location~text, the tested part marked and other unlearned words given furigana."""
    before, target, after = s["parts"]
    others = [r for r in con.execute(
        """SELECT o.surface, i.lemma, i.reading FROM occ o JOIN items i ON i.id=o.item_id
           WHERE o.sentence_id=? AND i.kind='word' AND i.id<>? AND i.band IN ('new','young')""", (s["id"], item_id))
        if r["surface"] and r["surface"] == r["lemma"] and r["reading"] and r["reading"] != r["lemma"]]   # uninflected only

    def ruby(text: str) -> str:
        for r in sorted(others, key=lambda r: -len(r["surface"])):
            if r["surface"] in text and R0 not in text.split(r["surface"])[0][-1:]:
                text = text.replace(r["surface"], f"{R0}{r['surface']}{R1}{r['reading']}{R2}", 1)
        return text
    if target and s.get("chunks") and len(s["chunks"]) > 1:      # a pattern with a gap: only its fixed parts are marked
        inner = "".join((T0 + _clean(t) + T1) if on else _clean(t) for t, on in patterns.pieces(target, s["chunks"]))
        text = f"{ruby(_clean(before))}{inner}{ruby(_clean(after))}"
    else:
        text = f"{ruby(_clean(before))}{T0}{_clean(target)}{T1}{ruby(_clean(after))}" if target else ruby(_clean(s["text"]))
    return f"{s['source_id']}~{_clean(s['location']).replace('~', '-')}~{text}"


# ---- what the reader is told about your words ---------------------------------------------------------
MAX_FILTER = 16 * 1024      # bytes: a filter is held in the device's memory while a book is open


def fnv(data: bytes) -> int:
    h = 0xcbf29ce484222325
    for b in data:
        h = ((h ^ b) * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return h


def _spread(h: int) -> tuple[int, int]:
    """Two well-mixed 32-bit numbers from one hash (FNV alone leaves like words too alike)."""
    M = 0xFFFFFFFFFFFFFFFF
    h ^= h >> 33
    h = (h * 0xFF51AFD7ED558CCD) & M
    h ^= h >> 33
    h = (h * 0xC4CEB9FE1A85EC53) & M
    h ^= h >> 33
    return h & 0xFFFFFFFF, (h >> 32) | 1


def word_filter(keys, bits_each: int = 16) -> bytes:
    """A Bloom filter over strings: "SBL1", the number of bits, the number of hashes, the bits.
    The device asks it "is this one of them?" and gets "certainly not" or "almost certainly"
    (lib/Sumitsubo/ReaderLink.cpp reads it with the same hash)."""
    keys = sorted({k for k in keys if k})
    m = max(64, min(MAX_FILTER * 8, len(keys) * bits_each))
    k = max(1, min(14, round(m / max(1, len(keys)) * 0.693)))
    bits = bytearray((m + 7) // 8)
    for key in keys:
        a, b = _spread(fnv(key.encode("utf-8")))
        for i in range(k):
            bit = (a + i * b) % m
            bits[bit >> 3] |= 1 << (bit & 7)
    return b"SBL1" + m.to_bytes(4, "little") + bytes([k]) + bytes(bits)


def filter_has(data: bytes, key: str) -> bool:
    m, k = int.from_bytes(data[4:8], "little"), data[8]
    a, b = _spread(fnv(key.encode("utf-8")))
    return all(data[9 + (((a + i * b) % m) >> 3)] & (1 << (((a + i * b) % m) & 7)) for i in range(k))


def _stem(lemma: str, reading: str) -> tuple[str, str]:
    """The part of a word furigana is written over: 考える/かんがえる -> 考/かんが."""
    from .dictdata import hira  # noqa: PLC0415
    reading = hira(reading)
    while lemma and reading and lemma[-1] == reading[-1] and "\u3040" <= lemma[-1] <= "\u309f":
        lemma, reading = lemma[:-1], reading[:-1]
    return lemma, reading


def write_reader_link(con, root: Path):
    """Beside the deck: which words have a card, which readings you no longer need furigana for,
    and for each book sent to the reader how readable it is and which of its words are new."""
    from .dictdata import hira, kanji_of  # noqa: PLC0415
    words = [r[0] for r in con.execute("SELECT DISTINCT i.lemma FROM items i JOIN cards c ON c.item_id=i.id WHERE i.kind='word' AND i.band<>'suspended'")]
    (root / "words.bloom").write_bytes(word_filter(words, 14))
    known = set()
    for r in con.execute("SELECT lemma, reading FROM items WHERE kind='word' AND band='mature' AND reading IS NOT NULL"):
        if kanji_of(r["lemma"]):
            known.add(f"{r['lemma']}\t{hira(r['reading'])}")
            stem, rd = _stem(r["lemma"], r["reading"])
            if stem and rd and kanji_of(stem):
                known.add(f"{stem}\t{rd}")
    for r in con.execute("SELECT lemma, reading FROM items WHERE kind='kanji' AND band='mature'"):
        known.add(f"{r['lemma']}\t{hira(r['reading'] or '')}")        # one kanji with one of its readings
    (root / "known.bloom").write_bytes(word_filter(known, 12))
    for old in root.glob("new-*.bloom"):
        old.unlink()
    lines = []
    for s in con.execute("SELECT id, book FROM sources WHERE status='done' AND book IS NOT NULL ORDER BY id"):
        fresh = {r[0] for r in con.execute(
            """SELECT DISTINCT o.surface FROM occ o JOIN items i ON i.id=o.item_id
               WHERE o.source_id=? AND i.kind='word' AND i.band='new' AND o.surface IS NOT NULL""", (s["id"],))
            if r[0] and (kanji_of(r[0]) or len(r[0]) >= 3)}          # a short kana word would be marked inside other words
        n_new = con.execute("""SELECT COUNT(DISTINCT o.item_id) FROM occ o JOIN items i ON i.id=o.item_id
                               WHERE o.source_id=? AND i.kind='word' AND i.band='new'""", (s["id"],)).fetchone()[0]
        (root / f"new-{s['id']}.bloom").write_bytes(word_filter(fresh, 20))
        cov = analyze.coverage(con, s["id"])
        lines.append("\t".join(str(x) for x in (Path(s["book"]).name, s["id"], round(cov["readable"] * 10), n_new,
                                               max((len(x.encode("utf-8")) for x in fresh), default=0))))
    (root / "books.tsv").write_text("".join(l + "\n" for l in lines), encoding="utf-8")
    # forms.tsv: for each word card not yet mature whose word is in a book on the reader, how the
    # word is written in those books and the readings furigana gives it. The device uses it between
    # syncs: a word you have started is no longer marked as new, and one that became mature loses
    # its furigana, without waiting for the desktop. Columns: card id, written forms (new words
    # only), "base\x1ereading" keys; lists separated by \x1f.
    out = []
    rows = con.execute(
        """SELECT d.guid, i.id, i.lemma, i.reading, i.band FROM device_cards d JOIN items i ON i.id=d.item_id
           WHERE d.skill='word' AND i.kind='word' AND i.band IN ('new', 'young')
             AND i.id IN (SELECT o.item_id FROM occ o JOIN sources s ON s.id=o.source_id WHERE s.status='done' AND s.book IS NOT NULL)
           ORDER BY d.guid""").fetchall()
    for r in rows:
        forms = sorted({x[0] for x in con.execute(
            """SELECT DISTINCT o.surface FROM occ o JOIN sources s ON s.id=o.source_id
               WHERE o.item_id=? AND s.book IS NOT NULL AND o.surface IS NOT NULL""", (r["id"],))
            if x[0] and (kanji_of(x[0]) or len(x[0]) >= 3)}) if r["band"] == "new" else []
        keys = []
        if r["reading"] and kanji_of(r["lemma"]):
            keys.append(f"{r['lemma']}\x1e{hira(r['reading'])}")
            stem, rd = _stem(r["lemma"], r["reading"])
            if stem and rd and kanji_of(stem) and stem != r["lemma"]:
                keys.append(f"{stem}\x1e{rd}")
        if forms or keys:
            out.append(f"{r['guid']}\t{chr(31).join(forms)}\t{chr(31).join(keys)}\n")
    (root / "forms.tsv").write_text("".join(out), encoding="utf-8")


def _occ(con, item_ids) -> str:
    ids = list(item_ids)
    rows = con.execute(f"SELECT source_id, SUM(n) FROM occ WHERE item_id IN ({','.join('?' * len(ids))}) GROUP BY source_id", ids).fetchall() if ids else []
    return ",".join(f"{r[0]}:{r[1]}" for r in rows)


def _found(con, item_id: int) -> str:
    """The same for a grammar pattern or a set phrase, which are counted in `hits`."""
    rows = con.execute("""SELECT h.source_id, SUM(h.n) FROM hits h JOIN items i ON i.key=h.pid AND i.kind=CASE h.kind WHEN 'g' THEN 'grammar' ELSE 'phrase' END
                          WHERE i.id=? GROUP BY h.source_id""", (item_id,)).fetchall()
    return ",".join(f"{r[0]}:{r[1]}" for r in rows)


def write_grammar(con, root: Path) -> int:
    """The grammar list of each source, for the reader (deck/grammar/N.tsv). Returns how many sources have one."""
    folder = root / "grammar"
    (folder / "e").mkdir(parents=True, exist_ok=True)
    kept, used = set(), {}
    for s in con.execute("SELECT id FROM sources WHERE status='done' ORDER BY id").fetchall():
        rows = patterns.grammar_list(con, s["id"], shown=2)
        if not rows:
            continue
        kept.add(f"{s['id']}.tsv")
        with open(folder / f"{s['id']}.tsv", "w", encoding="utf-8", newline="\n") as f:
            for r in rows:
                sents = SEP.join("".join((T0 + _clean(t) + T1) if on else _clean(t) for t, on in x["pieces"]) for x in r["sentences"] if len(x["text"]) <= 160)
                f.write("\t".join((_clean(r["shown"]), str(r["n"]), r["register"], _clean(r["text"]), sents, r["id"], "1" if r["pinned"] else "")) + "\n")
                if r["more"]:
                    used[r["id"]] = r["more"]
    for old in folder.glob("*.tsv"):
        if old.name not in kept:
            old.unlink()
    # What your grammar dictionaries say of each pattern in use, as text the reader pages through.
    entries = set()
    for pid, more in used.items():
        text = ""
        for x in more:
            piece = f"[{x['title']}] {x['head']}\n{x['text'].strip()}\n\n"
            if text and len(text) + len(piece) > ENTRY_CHARS:
                break
            text += piece
        text = "\n".join(_clean(line) for line in text[:ENTRY_CHARS].splitlines()).strip()
        if text:
            entries.add(f"{pid}.entry")
            (folder / "e" / f"{pid}.entry").write_text(text + "\n", encoding="utf-8", newline="\n")
    for old in (folder / "e").iterdir():       # also the .txt files 0.19.0 wrote, which a Library showed as books
        if old.is_file() and old.name not in entries:
            old.unlink()
    return len(kept)


def write_phrases(con, root: Path) -> int:
    """phrases.tsv: the set phrases of talks under their jobs, for the reader to tick. Returns how many."""
    n = 0
    with open(root / "phrases.tsv", "w", encoding="utf-8", newline="\n") as f:
        for job in patterns.phrase_list(con):
            f.write("\t".join(("@", _clean(job["name"]), _clean(job["prompt"]))) + "\n")
            for p in job["phrases"]:
                x = p["sentence"]
                sent = "".join((T0 + _clean(t) + T1) if on else _clean(t) for t, on in x["pieces"]) if x and sum(len(t) for t, _ in x["pieces"]) <= 160 else ""
                f.write("\t".join((p["id"], _clean(p["shown"]), str(p["n"]), "1" if p["said"] else "", sent)) + "\n")
                n += 1
    return n


MARKS = "sumitsubo/log/marks.csv"


def read_marks(con, text: str) -> dict:
    """Take in what was asked for on the reader (marks.csv): a pattern to be made a card or no
    longer, a phrase to say or no longer. Each line is acted on once; a shorter file than was read
    before is another card's, and is read from its start. Returns how many of each."""
    lines = [x for x in text.splitlines() if x.strip()]
    handled = int(db.setting(con, "device_marks_lines") or 0)
    if handled > len(lines):
        handled = 0
    stats = dict(pinned=0, unpinned=0, phrases=0, unphrased=0)
    for line in lines[handled:]:
        c = line.split(",")
        if len(c) < 4 or c[3] not in ("0", "1"):
            continue
        on = c[3] == "1"
        if c[1] == "g" and c[2] in patterns.grammar():
            patterns.pin(con, c[2], on)
            stats["pinned" if on else "unpinned"] += 1
        elif c[1] == "p" and c[2] in patterns.phrases():
            item = patterns.phrase_item(con, c[2], create=on)
            if item:
                say.mark(con, item, on)
                stats["phrases" if on else "unphrased"] += 1
    db.set_setting(con, "device_marks_lines", len(lines))
    if any(stats.values()):
        analyze.rebuild_cards(con)
    return stats


def told_marks(st: dict | None) -> list[str]:
    if not st or not any(st.values()):
        return []
    parts = [f"{st['pinned']} patterns made cards" if st["pinned"] else "", f"{st['unpinned']} pattern cards removed" if st["unpinned"] else "",
             f"{st['phrases']} phrases marked to say" if st["phrases"] else "", f"{st['unphrased']} phrases no longer to say" if st["unphrased"] else ""]
    return ["Asked for on the reader: " + ", ".join(p for p in parts if p) + "."]


BIG_EM = 88          # pixels: the size of the word at the top of a kanji card on the reader
BIG_FRONT_EM = 144   # and on the card's front, where it stands alone (big2.bin; the reader draws a long word smaller)
ENTRY_CHARS = 5000   # of your dictionaries' text about one pattern, as much as the reader is given


def big_font(con) -> tuple[str, int] | None:
    """The font file the large characters are drawn from: the one named in the setting "big_font",
    or a Japanese serif found on this computer."""
    import shutil  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    named = db.setting(con, "big_font")
    if named and Path(named).exists():
        return named, 0
    if shutil.which("fc-match"):
        for want in ("Noto Serif CJK JP", "Noto Serif JP", "serif:lang=ja", ":lang=ja"):
            try:
                out = subprocess.run(["fc-match", "-f", "%{file}|%{index}|%{lang}", want], capture_output=True, text=True, timeout=20).stdout
            except (OSError, subprocess.SubprocessError):
                break
            file, _, rest = out.partition("|")
            index, _, lang = rest.partition("|")
            if file and Path(file).exists() and "ja" in lang.split("|"):
                return file, int(index or 0)
    for known in ("/System/Library/Fonts/ヒラギノ明朝 ProN.ttc", "/System/Library/Fonts/Hiragino Mincho ProN.ttc", "C:/Windows/Fonts/yumin.ttf", "C:/Windows/Fonts/msmincho.ttc"):
        if Path(known).exists():
            return known, 0
    return None


def write_big(con, root: Path, chars: set, em: int = BIG_EM, name: str = "big.bin") -> int:
    """big.bin: each character of the words shown large on kanji cards, drawn here at the size the
    reader shows it, in four levels of grey. The reader has no room to draw outlines itself, and
    enlarging its 18-point letters leaves their edges ragged. Layout: "SBG2", em and line height
    (uint16), count (uint32); an index of (code point, offset) pairs, sorted; then per character
    width, height, left, top, advance (one byte each, left and top signed), the length of what
    follows (uint16), and its pixels row by row as runs: each byte is a level (0 white to 3
    black) in its top two bits and the run's length less one in the other six. Returns how many were written (0: no font found)."""
    import struct  # noqa: PLC0415
    out = root / name
    found = big_font(con) if chars else None
    if not found:
        out.unlink(missing_ok=True)
        return 0
    from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    try:
        font = ImageFont.truetype(found[0], em, index=found[1])
    except OSError:
        out.unlink(missing_ok=True)
        return 0
    ascent, descent = font.getmetrics()
    records = []
    for ch in sorted(chars):
        box = font.getbbox(ch)
        w, h = box[2] - box[0], box[3] - box[1]
        if w <= 0 or h <= 0 or w > 255 or h > 255:
            continue
        im = Image.new("L", (w, h), 0)
        ImageDraw.Draw(im).text((-box[0], -box[1]), ch, font=font, fill=255)
        levels = [(v * 3 + 127) // 255 for v in im.tobytes()]
        runs, i = bytearray(), 0
        while i < len(levels):
            n = 1
            while i + n < len(levels) and levels[i + n] == levels[i] and n < 64:
                n += 1
            runs.append(levels[i] << 6 | (n - 1))
            i += n
        records.append((ord(ch), struct.pack("<BBbbBH", w, h, max(-128, min(127, box[0])), max(-128, min(127, box[1])),
                                             min(255, round(font.getlength(ch))), len(runs)) + bytes(runs)))
    head = 12 + 8 * len(records)
    index, body = bytearray(), bytearray()
    for cp, rec in records:
        index += struct.pack("<II", cp, head + len(body))
        body += rec
    out.write_bytes(b"SBG2" + struct.pack("<HHI", em, ascent + descent, len(records)) + bytes(index) + bytes(body))
    return len(records)


LOOKUP = "sumitsubo/lookup"                # beside the deck, written once: it only changes with the dictionary
DEFAULT_LIST = "Looked up"


def lookup_lists(con) -> list[str]:
    """The word lists: sources made of words saved from the reader that are not a book's. A word
    looked up in the reader's Dictionary is saved to one of them."""
    names = [r["origin"][6:] for r in con.execute("SELECT origin FROM sources WHERE kind='saved' AND origin LIKE 'saved:_%' ORDER BY id")]
    return names or [DEFAULT_LIST]


def new_list(con, name: str) -> int:
    """An empty word list, for the reader to save looked-up words to (one per paper book, say)."""
    name = " ".join(_clean(name).split())[:60]
    if not name:
        raise ValueError("Give the list a name.")
    if con.execute("SELECT 1 FROM sources WHERE kind='saved' AND origin=?", ("saved:" + name,)).fetchone():
        raise ValueError(f"There is already a list named {name}.")
    return con.execute("INSERT INTO sources(kind, title, origin, status, added, options, priority) VALUES('saved',?,?,'done',?,'{}',1)",
                       (name, "saved:" + name, db.now())).lastrowid


PART_PX = 32          # a part's picture on the reader, square
WORDS_PER_KANJI = 80  # the commonest words listed for a kanji found by its parts


def _part_pictures(parts: list[str], font: tuple[str, int] | None) -> list[bytes | None]:
    """Each part drawn PART_PX square, one bit a pixel (set = ink), or None where the font has no
    shape for it. Pictures, because a reader's font may lack the rarer shapes (⺅, ⻌, 𠆢)."""
    if not font:
        return [None] * len(parts)
    from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    face = ImageFont.truetype(font[0], PART_PX - 4, index=font[1])
    missing = bytes(face.getmask("\U000F0000"))             # what the font draws for a character it lacks
    out = []
    for ch in parts:
        mask = face.getmask(ch)
        if not mask.getbbox() or bytes(mask) == missing:
            out.append(None)
            continue
        im = Image.new("L", (PART_PX, PART_PX), 0)
        box = ImageDraw.Draw(im).textbbox((0, 0), ch, font=face)
        ImageDraw.Draw(im).text(((PART_PX - box[0] - box[2]) / 2, (PART_PX - box[1] - box[3]) / 2), ch, font=face, fill=255)
        out.append(im.point(lambda v: 255 if v > 110 else 0).convert("1").tobytes())
    return out


def _write_parts(folder: Path, comp: dict, order: list[str], font) -> int:
    """parts.bin: what the reader needs to find a kanji by its parts.

    "SPT1", then uint16 parts, uint16 kanji, uint16 picture size, uint16 spare. Then:
      the kanji, a uint32 code point each, the commonest first: a kanji is named by its place here;
      the parts, by stroke count, 12 bytes each: uint32 code point of the shape shown, uint8 strokes,
        uint8 flags (1 = it has a picture), uint16 how many kanji have it, uint32 where its list starts
          (counted from the start of the lists);
      a picture per part (picture size squared / 8 bytes, a bit a pixel, set = ink);
      the lists: for each part the kanji that have it, as uint16 places, ascending."""
    import struct  # noqa: PLC0415
    from . import dictdata  # noqa: PLC0415
    place = {k: i for i, k in enumerate(order)}
    parts = sorted(comp["strokes"], key=lambda x: (comp["strokes"][x], ord(x)))
    having: dict = {x: [] for x in parts}
    for k, made in comp["kanji"].items():
        for x in set(made):
            having[x].append(place[k])
    shapes = [dictdata.PART_SHAPES.get(x, x) for x in parts]
    pictures = _part_pictures(shapes, font)
    for i, pic in enumerate(pictures):                      # the font lacks the shape: the kanji RADKFILE names it by
        if pic is None and shapes[i] != parts[i]:
            shapes[i] = parts[i]
            pictures[i] = _part_pictures([parts[i]], font)[0]
    head = b"SPT1" + struct.pack("<HHHH", len(parts), len(order), PART_PX, 0)
    table, lists, at = bytearray(), bytearray(), 0
    for i, x in enumerate(parts):
        mine = sorted(having[x])
        table += struct.pack("<IBBHI", ord(shapes[i]), comp["strokes"][x], 1 if pictures[i] else 0, len(mine), at)
        lists += struct.pack(f"<{len(mine)}H", *mine)
        at += 2 * len(mine)
    blank = bytes(PART_PX * PART_PX // 8)
    (folder / "parts.bin").write_bytes(head + struct.pack(f"<{len(order)}I", *(ord(k) for k in order)) + bytes(table)
                                       + b"".join(pic or blank for pic in pictures) + bytes(lists))
    return len(parts)


def write_lookup(card: Path, say=lambda s: None, force: bool = False, con=None) -> bool:
    """What the reader's Dictionary searches, beside the deck in /sumitsubo/lookup. Written once per
    dictionary version; returns whether it wrote.

    readings.tsv  to find a word by the kana typed: every reading in the dictionary with the written
                  forms it can have, a line each ("reading<TAB>form"), sorted by reading so the device
                  finds a prefix without holding anything in memory; common words first in a reading
    kanji.tsv     to go from a kanji to words: per kanji the commonest words written with it
                  ("kanji<TAB>form<TAB>reading"), sorted by kanji
    kanjiinfo.tsv what to show of a kanji itself: "kanji<TAB>on<TAB>kun<TAB>meanings<TAB>JLPT level
                  <TAB>school grade<TAB>strokes", sorted by kanji; what it has none of is empty
    parts.bin     to find a kanji by the parts one recognises (see _write_parts); only when the
                  component files are there (sumitsubo setup fetches them)"""
    from . import dictdata  # noqa: PLC0415
    import sqlite3  # noqa: PLC0415
    folder = card / LOOKUP
    if not dictdata.db_path().exists():               # no dictionary built yet (sumitsubo setup): nothing to index
        return False
    comp = dictdata.components()
    dcon = sqlite3.connect(dictdata.db_path())
    try:
        def rows_of(sql):                           # a dictionary built by an older version lacks some tables
            try:
                return dcon.execute(sql).fetchall()
            except sqlite3.OperationalError:
                return []
        version = (rows_of("SELECT value FROM meta WHERE key='version'") or [[f"built {int(dictdata.db_path().stat().st_mtime)}"]])[0][0]
        stamp = f"4 {version} parts {comp['version'] if comp else 'none'}"
        mark = folder / "version"
        whole = all((folder / n).exists() and (folder / n).stat().st_size for n in ("readings.tsv", "kanji.tsv", "kanjiinfo.tsv"))
        if not force and whole and mark.exists() and mark.read_text(encoding="utf-8").strip() == stamp:
            return False                    # an empty file is a card taken out before it was written: again, then
        rank = dict(rows_of("SELECT term, rank FROM freq"))
        common = {r[0] for r in dcon.execute("SELECT form FROM forms WHERE common=1")}
        rows, written_as = set(), set()
        for term, reading in dcon.execute("SELECT term, reading FROM readings"):
            rows.add((dictdata.hira(reading), term))
            written_as.add((term, dictdata.hira(reading)))
        # a word written in kana: when it has no other form, or is usually written so
        written = {(seq, d) for seq, d in dcon.execute("SELECT seq, dict FROM forms WHERE is_kana=0")}
        usually = {(seq, d) for seq, d in dcon.execute("SELECT seq, dict FROM entries WHERE uk=1")}
        for form, seq, d in dcon.execute("SELECT form, seq, dict FROM forms WHERE is_kana=1"):
            if (seq, d) not in written or (seq, d) in usually:
                rows.add((dictdata.hira(form), form))
        has_strokes = "strokes" in {r[1] for r in dcon.execute("PRAGMA table_info(kanji)")}    # a dictionary built since 0.15.0
        kanji_info = rows_of(f"SELECT literal, ons, kuns, meaning, jlpt, grade, freq, {'strokes' if has_strokes else 'NULL'} FROM kanji")
        kanji_freq = {lit: (freq if freq else 10**6, grade if grade else 99) for lit, freq, grade in rows_of("SELECT literal, freq, grade FROM kanji")}
    finally:
        dcon.close()
    ok = lambda s: bool(s) and "\t" not in s and "\n" not in s and len(s) <= 40   # noqa: E731
    order_of = lambda form: (form not in common, rank.get(form, 10**9), form)       # noqa: E731
    usable = [(r, f) for r, f in rows if ok(r) and ok(f)]
    usable.sort(key=lambda x: (x[0].encode("utf-8"), *order_of(x[1])))
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "readings.tsv", "w", encoding="utf-8", newline="\n") as f:
        for r, form in usable:
            f.write(f"{r}\t{form}\n")
    # per kanji, the commonest words written with it; the kanji alone, when it is a word, first
    by_kanji: dict = {}
    for form, reading in sorted((x for x in written_as if ok(x[0]) and ok(x[1])), key=lambda x: (len(x[0]) > 1, *order_of(x[0]), x[1])):
        for ch in dict.fromkeys(form):
            if "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf":
                mine = by_kanji.setdefault(ch, [])
                if len(mine) < WORDS_PER_KANJI:
                    mine.append((form, reading))
    with open(folder / "kanji.tsv", "w", encoding="utf-8", newline="\n") as f:
        for ch in sorted(by_kanji, key=lambda c: c.encode("utf-8")):
            for form, reading in by_kanji[ch]:
                f.write(f"{ch}\t{form}\t{reading}\n")
    flat = lambda s: " ".join((s or "").split())[:150]   # noqa: E731
    with open(folder / "kanjiinfo.tsv", "w", encoding="utf-8", newline="\n") as f:
        for lit, ons, kuns, meaning, jlpt, grade, freq, strokes in sorted(kanji_info, key=lambda r: r[0].encode("utf-8")):
            level = analyze.kanji_level(dict(literal=lit, jlpt=jlpt, freq=freq), lit)
            f.write(f"{lit}\t{flat(ons)}\t{flat(kuns)}\t{flat(meaning)}\t{level or ''}\t{grade or ''}\t{strokes or ''}\n")
    parts = 0
    if comp:
        order = sorted(comp["kanji"], key=lambda k: (*kanji_freq.get(k, (10**6, 99)), ord(k)))
        parts = _write_parts(folder, comp, order, big_font(con) if con is not None else None)
    elif (folder / "parts.bin").exists():
        (folder / "parts.bin").unlink()
    mark.write_text(stamp + "\n", encoding="utf-8")
    size = sum((folder / n).stat().st_size for n in ("readings.tsv", "kanji.tsv")) // 1024 // 1024
    say(f"Wrote the Dictionary's word index ({len(usable):,} readings, {size} MB)"
        + (f" and {parts} kanji parts." if parts else ". Kanji parts are missing: run sumitsubo setup to fetch them."))
    return True


def retention(con) -> float:
    """The share of reviews you aim to get right: the scheduler sets each interval so that recall
    has fallen to this by the due day. 0.90 unless set on the Study settings page."""
    try:
        return min(0.97, max(0.70, float(db.setting(con, "retention") or 0.9)))
    except ValueError:
        return 0.9


def _scheduler(con):
    from fsrs import Scheduler  # noqa: PLC0415
    return Scheduler(desired_retention=retention(con), learning_steps=(), relearning_steps=(), enable_fuzzing=False)   # as lib/Sumitsubo/Fsrs.cpp


def replay_states(con, lines: list[str], upto: int) -> dict:
    """Where each card stands after the first `upto` lines of the device's log, worked out exactly
    as the device does (lib/Sumitsubo/Study.cpp, Study::event). The deck carries these, so the
    device only has to add the reviews made since. Per card id: stability, difficulty, last day,
    due day (zeros while new), the day of its last miss, the day it was started on the device, and
    its recent misses."""
    import datetime as dt  # noqa: PLC0415

    from fsrs import Card, Rating, State  # noqa: PLC0415
    sch = _scheduler(con)
    at = lambda d: dt.datetime(1970, 1, 1, 12, tzinfo=dt.timezone.utc) + dt.timedelta(days=d)   # noqa: E731
    out: dict = {}

    def get(guid):
        if guid not in out:
            row = con.execute("SELECT seed FROM device_cards WHERE guid=?", (guid,)).fetchone()
            parts = ((row["seed"] if row else "") or "").split(",")
            mem = (float(parts[0]), float(parts[1]), int(parts[2]), int(parts[3])) if len(parts) == 4 else None
            out[guid] = dict(mem=mem, seeded=mem is not None, last_again=0, started=0, again=0)
        return out[guid]
    for line in lines[:upto]:
        c = line.strip().split(",")
        if len(c) < 3 or not c[0].isdigit() or int(c[0]) <= 0:
            continue
        d, what, s = int(c[0]), c[2], get(c[1])
        if what in ("1", "2", "3", "4"):
            if not s["started"] and not s["seeded"] and s["mem"] is None:
                s["started"] = d
            if what == "1":
                if d - s["last_again"] > 30:
                    s["again"] = 0
                s["again"] = min(255, s["again"] + 1)
                s["last_again"] = d
            m = s["mem"]
            card = Card(state=State.Review, step=None, stability=m[0], difficulty=m[1], last_review=at(m[2]), due=at(m[3])) if m else Card()
            card, _ = sch.review_card(card, Rating(int(what)), at(d))
            s["mem"] = (float(card.stability), float(card.difficulty), (card.last_review - at(0)).days, (card.due - at(0)).days)
        elif what == "known":
            s["mem"] = (365.0, 5.0, d, d + 240 + int(c[1], 16) % 241)
        elif what == "undo" and len(c) >= 9:
            was = s["mem"] is not None
            s["mem"] = (float(c[3]), float(c[4]), int(c[5]), int(c[6])) if float(c[3]) > 0 else None
            s["again"], s["last_again"] = int(c[7]), int(c[8])
            if was and s["mem"] is None:
                s["started"] = 0
    return out


def _current(con) -> tuple[dict, int]:
    """The cards' states to write into the deck, and how many lines of the device's log they
    include: from the copy of the log kept at the last sync, when it is the log the desktop has read."""
    p = config.data_dir() / "device-log.csv"
    upto = int(db.setting(con, "device_log_lines") or 0)
    if not upto or not p.exists():
        return {}, 0
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    if len(lines) < upto:
        return {}, 0
    return replay_states(con, lines, upto), upto


SAY_SHARE = 3       # of the new cards, one in this many is a "say it" card while any wait (see _new_order)


def _new_order(con, is_new, say_cards=frozenset()) -> dict:
    """The order in which new cards are introduced, over the whole library. Per card id, from 1.

    First what the sources marked First need, and the talks you will give: every card whose word
    occurs in one of them, the most frequent across those sources first, wherever the word was first
    met. Then the Normal sources and then the Later ones, each group taken in turn, a card from
    each source at a time, so that no source waits for another to be finished. Within that, words of
    one family are brought together (families.pull).

    A "say it" card (only those in say_cards are in the deck) follows its word's reading card when
    that is still new, which is the case for a talk's words. The others, whose words are already
    under way, are spread through the queue, one to every SAY_SHARE cards, so that they neither
    wait behind every new word nor hold the new words up."""
    first = [r[0] for r in con.execute("SELECT id FROM sources WHERE COALESCE(priority,2)=1 OR COALESCE(talk,0)=1")]
    need: dict = {}
    if first:
        marks = ",".join("?" * len(first))
        for r in con.execute(f"SELECT item_id, SUM(n) FROM occ WHERE source_id IN ({marks}) GROUP BY item_id", first):
            need[("w", r[0])] = r[1]
        for r in con.execute(f"""SELECT wk.kanji_id, SUM(o.n) FROM word_kanji wk JOIN occ o ON o.item_id=wk.word_id
                                 WHERE o.source_id IN ({marks}) GROUP BY wk.kanji_id""", first):
            need[("k", r[0])] = r[1]
    top, rest, key_of, to_say, item_of = [], {}, {}, [], {}
    for c in con.execute("""SELECT c.id, c.kind, c.item_id, c.source_id, c.rank, COALESCE(s.priority,2) AS pr, i.freq
                            FROM cards c JOIN items i ON i.id=c.item_id LEFT JOIN sources s ON s.id=c.source_id
                            WHERE i.band<>'suspended' ORDER BY c.source_id, c.rank"""):
        if (c["kind"] == "produce" and c["id"] not in say_cards) or not is_new(c["id"]):
            continue
        if c["kind"] == "produce":
            to_say.append(c)
            continue
        if c["kind"] in ("word", "colloc"):
            item_of[c["id"]] = c["item_id"]
        n = need.get(("k" if c["kind"] == "kanji" else "w", c["item_id"]), 0)
        if n or c["pr"] == 1:
            key = (-n, c["freq"] or 10**9, c["kind"] == "kanji", c["item_id"])
            top.append(key + (0, c["id"]))
            if c["kind"] in ("word", "colloc"):
                key_of[c["item_id"]] = key
        else:
            rest.setdefault(c["pr"], {}).setdefault(c["source_id"], []).append(c["id"])
    spread = []
    for c in to_say:
        if c["item_id"] in key_of:
            top.append(key_of[c["item_id"]] + (1, c["id"]))      # straight after its word
        else:
            spread.append(c["id"])
    order = [t[-1] for t in sorted(top)]
    for pr in sorted(rest):
        queues = [rest[pr][s] for s in sorted(rest[pr], key=lambda s: s or 0)]
        for k in range(max(len(q) for q in queues)):
            order += [q[k] for q in queues if k < len(q)]
    if (db.setting(con, "family_order") or "1") != "0":
        order = families.pull(order, item_of, families.primary(con))
    if spread:
        mixed, waiting = [], list(spread)
        for n, cid in enumerate(order):
            mixed.append(cid)
            if waiting and n % (SAY_SHARE - 1) == SAY_SHARE - 2:
                mixed.append(waiting.pop(0))
        order = mixed + waiting
    return {cid: n + 1 for n, cid in enumerate(order)}


class OtherProfile(RuntimeError):
    """The card or device was last written by another profile."""


def profile_id(con) -> str:
    """What tells this profile's decks from another's: made once, kept in its database."""
    import secrets  # noqa: PLC0415
    pid = db.setting(con, "profile_id")
    if not pid:
        pid = secrets.token_hex(4)
        db.set_setting(con, "profile_id", pid)
    return pid


def check_owner(con, deck_ini: str | None, force: bool = False) -> None:
    """Refuse a card whose deck another profile wrote: its reviews would be taken for this one's.
    A card with no deck, or one from before profiles, belongs to whoever syncs it first."""
    if force or not deck_ini:
        return
    vals = dict(line.split("=", 1) for line in deck_ini.splitlines() if "=" in line)
    theirs = vals.get("profile_id", "").strip()
    if theirs and theirs != profile_id(con):
        name = vals.get("profile", "").strip() or "default"
        mine = config.profile() or "default"
        raise OtherProfile(f"This reader belongs to the profile \"{name}\", and you are working in \"{mine}\". "
                           f"Sync it there (sumitsubo --profile {name} sync ...), or add --force to take it over: "
                           "its reviews will then count for this profile.")


KIND_CODE = dict(W=0, K=1, C=2, X=3, L=4, P=5, G=6)     # as enum Kind in lib/Sumitsubo/Deck.h


def write_index(root: Path, index: list, states: dict | None = None, state_lines: int = 0) -> None:
    """index.bin and occ.bin: what the device schedules from. A reader has too little memory to hold
    a record for every card, so it goes through these two files instead, a block at a time.

    index.bin: "SIX1", then four uint32 (cards, bytes per record = 56, lines of the device's log
    already counted in the states below, the largest item id), then one record per card, in the
    order of cards.tsv:
        uint64 id   uint32 offset of its line in cards.tsv   int32 item
        float32 stability, float32 difficulty, int32 last day, int32 due day: where the card
          stands after those lines of the log (zeros = new)
        uint16 rank   uint16 first source   uint8 kind
        uint8 flags (1 it had a state when it was first written to a device, 2 saved in the reader)
        uint8 occurrences   uint8 members
        int32 day of its last miss   int32 day it was started on the device (0 = not there)
        uint32 its place among the new cards, from 1 (0 = not new)   uint8 recent misses   3 spare
    occ.bin: "SOC1", then per card, in the same order: its occurrences as (uint16 source, uint16
    count), then a contrast card's member items as uint32. Contrast cards come after all others."""
    import struct  # noqa: PLC0415
    states = states or {}
    recs, occs, top = bytearray(), bytearray(b"SOC1"), 0
    for guid, kind, item, rank, source, seed, occ, first, offset, members, order in index:
        st = df = 0.0
        last = due = last_again = started = again = 0
        parts = str(seed).split(",") if seed else []
        if len(parts) == 4:
            st, df, last, due = float(parts[0]), float(parts[1]), int(parts[2]), int(parts[3])
        now = states.get(guid)
        if now:
            st, df, last, due = now["mem"] or (0.0, 0.0, 0, 0)
            last_again, started, again = now["last_again"], now["started"], now["again"]
        pairs = [(int(a), int(b)) for a, b in (x.split(":") for x in str(occ).split(",") if ":" in x)][:255]
        members = members[:255]
        top = max([top, int(item or 0)] + members)
        recs += struct.pack("<QIiffiiHHBBBBiiIB3x", int(guid, 16), offset, int(item or 0), st, df, last, due,
                            min(65535, int(rank or 0)), min(65535, int(source or 0)), KIND_CODE.get(kind, 5),
                            (1 if len(parts) == 4 else 0) | (2 if first else 0), len(pairs), len(members),
                            last_again, started, order if st <= 0 else 0, again)
        for a, b in pairs:
            occs += struct.pack("<HH", min(65535, a), min(65535, b))
        for m in members:
            occs += struct.pack("<I", m)
    (root / "index.bin").write_bytes(b"SIX1" + struct.pack("<IIII", len(index), 56, state_lines, top) + bytes(recs))
    (root / "occ.bin").write_bytes(bytes(occs))


def write(con, dest: Path | None = None) -> Path:
    root = (dest or config.data_dir() / "device") / "sumitsubo" / "deck"
    root.mkdir(parents=True, exist_ok=True)
    tables(con)
    wanted = {r[0] for r in con.execute("SELECT item_id FROM wanted")}
    (root / "deck.txt").unlink(missing_ok=True)       # its name before 0.4.4; Matcha's library listed it as a book
    now, n = db.now(), 0
    with_card = set()
    large: set = set()                                  # the characters shown large on kanji cards
    index: list = []                                    # per card, for index.bin and occ.bin
    at = 0                                              # bytes written to cards.tsv so far
    states, state_lines = _current(con)                 # where the device's own reviews have brought each card
    seeds = {r["guid"]: r["seed"] for r in con.execute("SELECT guid, seed FROM device_cards")}

    def is_new(card_id):                                # as the device will see it
        g = guid_of.get(card_id)
        return states[g]["mem"] is None if g in states else not seeds.get(g)
    guid_of = {r["id"]: r["guid"] for r in con.execute("SELECT id, guid FROM cards")}
    from . import dictdata  # noqa: PLC0415
    dic = dictdata.Dictionary() if dictdata.db_path().exists() else None

    family_of, family_of_kanji = families.texts(con)

    def about(lemma, reading, item_id):                 # a word's class and kinds, from the dictionary, and its family
        e = dic.lookup(lemma, reading) if dic else None
        e = e if e and not e.get("custom") else {}
        return SEP.join((dictdata.word_class(e.get("pos") or ""), (e.get("kinds") or "").replace(",", ", "), _clean(family_of(item_id)))).rstrip(SEP)

    def about_kanji(literal):                           # every reading of the kanji, its strokes, and its family
        k = (dic.kanji(literal) if dic and len(literal) == 1 else None) or {}
        return SEP.join((k.get("ons") or "", k.get("kuns") or "", str(k.get("strokes") or ""), _clean(family_of_kanji(literal)))).rstrip(SEP)
    # Which "say it" cards the deck carries (say.for_deck): a word's reading card must be under way.
    reads = {r["item_id"]: r["id"] for r in con.execute("SELECT id, item_id FROM cards WHERE kind IN ('word','colloc')")}
    studied = {r[0] for r in con.execute("SELECT item_id FROM memory WHERE skill='word'")}

    def word_is_new(item_id):
        g = guid_of.get(reads.get(item_id))
        if g is None:
            return False
        if g in states:
            return states[g]["mem"] is None
        return not seeds[g] if g in seeds else item_id not in studied
    said = say.marked(con)
    say_cards = say.for_deck(con, word_is_new, set(seeds))
    also = say.alternatives(con)
    card_id = {}                                        # guid -> card id, for the order
    with open(root / "cards.tsv", "w", encoding="utf-8", newline="\n") as f:
        def line(*cols):
            nonlocal at
            text = "\t".join(_clean(c) if i not in (9, 13) else str(c) for i, c in enumerate(cols)) + "\n"
            f.write(text)
            members = [int(x) for x in str(cols[8]).split(",") if x.strip().isdigit()] if cols[1] == "X" else []
            index.append([cols[0], cols[1], cols[2], cols[3], cols[4], cols[5], cols[6], "1" in cols[12], at, members, 0])   # noqa: E501
            at += len(text.encode("utf-8"))
        for c in con.execute("SELECT c.* FROM cards c JOIN items i ON i.id=c.item_id WHERE i.band<>'suspended' ORDER BY c.kind='produce', c.source_id, c.rank").fetchall():
            if c["kind"] == "produce" and c["id"] not in say_cards:
                continue                                           # it waits on the desktop for its turn
            v = cards.view(con, c, also)
            k = KIND[v["kind"]]
            it = con.execute("SELECT kind FROM items WHERE id=?", (v["item_id"],)).fetchone()
            seed = _seed(con, v["guid"], v["item_id"], v["kind"] if v["kind"] in cards.OWN_SKILL else it["kind"])
            seeds.setdefault(v["guid"], seed)
            card_id[v["guid"]] = v["id"]
            sents = SEP.join(_sentence(con, s, v["item_id"]) for s in v["sentences"])
            con.execute("UPDATE device_cards SET sentences=? WHERE guid=?", (",".join(str(s["id"]) for s in v["sentences"]), v["guid"]))
            first = "1" if v["item_id"] in wanted else ""          # saved in the reader: before every other new card
            first += "s" if v["item_id"] in said else ""           # marked as a word to say
            if k in "WL":
                with_card.add(v["item_id"]) if k == "W" else None
                line(v["guid"], k, v["item_id"], v["rank"], v["source_id"] or 0, seed, _occ(con, [v["item_id"]]),
                     v["lemma"], v["reading"], sents, v["gloss"], v["register"] or "", first, about(v["lemma"], v["reading"], v["item_id"]))
            elif k == "P" and v["phrase"]:                         # a set phrase: asked with its job, answered by any phrase that does it
                line(v["guid"], k, v["item_id"], v["rank"], v["source_id"] or 0, seed, _found(con, v["item_id"]),
                     v["lemma"], "", sents, v["gloss"], cards.also_text(v), "s", "set phrase")
            elif k == "P":
                line(v["guid"], k, v["item_id"], v["rank"], v["source_id"] or 0, seed, _occ(con, [v["item_id"]]),
                     v["lemma"], v["reading"], sents, v["gloss"], cards.also_text(v), "s",
                     about(v["lemma"], v["reading"], v["item_id"]))
            elif k == "G":                                         # a pinned grammar pattern: its register stands where a word's class does
                line(v["guid"], k, v["item_id"], v["rank"], v["source_id"] or 0, seed, _found(con, v["item_id"]),
                     v["lemma"], "", sents, v["gloss"], "", "", v["register"] or "")
            elif k == "C":
                with_card.add(v["item_id"])
                line(v["guid"], k, v["item_id"], v["rank"], v["source_id"] or 0, seed, _occ(con, [v["item_id"]]),
                     v["lemma"], v["reading"], sents, v["gloss"], v["hint"] or "", first, about(v["lemma"], v["reading"], v["item_id"]))
            else:   # kanji in context: the words that use this reading, the one from your source first
                words = SEP.join(f"{w['lemma']}~{w['reading']}~{_clean(w['gloss']).replace('~', '-')}" for w in v["words"])
                large.update(v["words"][0]["lemma"] if v["words"] else v["lemma"])
                one = con.execute("""SELECT s.id, s.text, s.location, s.source_id, o.surface FROM occ o JOIN sentences s ON s.id=o.sentence_id
                                     WHERE o.item_id=? ORDER BY LENGTH(s.text) LIMIT 1""", (v["words"][0]["id"],)).fetchone() if v["words"] else None
                sent = ""
                if one and one["surface"] and one["surface"] in one["text"]:
                    a, b = one["text"].split(one["surface"], 1)
                    sent = _sentence(con, dict(id=one["id"], parts=(a, one["surface"], b), text=one["text"], location=one["location"], source_id=one["source_id"]), v["words"][0]["id"])
                line(v["guid"], k, v["item_id"], v["rank"], v["source_id"] or 0, seed, _occ(con, [w["id"] for w in v["words"]]),
                     v["lemma"], v["reading"], words, v["gloss"], sent, "", about_kanji(v["lemma"]))
            n += 1
        for c in contrast.listing(con, limit=10**9):          # contrast cards: one line per set
            ms = c["members"]
            if len(ms) < 2:
                continue
            parts = []
            for m in ms:
                w = m.get("word") or {}
                s = con.execute("""SELECT s.text, o.surface FROM occ o JOIN sentences s ON s.id=o.sentence_id
                                   WHERE o.item_id=? ORDER BY LENGTH(s.text) LIMIT 1""", (m["id"],)).fetchone() if c["kind"] in ("sound", "keigo") else None
                sent = ""
                if s and s["surface"] and s["surface"] in s["text"] and len(s["text"]) <= 40:
                    a, b = s["text"].split(s["surface"], 1)
                    sent = f"{_clean(a)}{T0}{s['surface']}{T1}{_clean(b)}"
                parts.append("~".join(_clean(x).replace("~", "-") for x in (
                    m["lemma"], w.get("lemma") or m["lemma"], w.get("reading") or m["reading"], w.get("gloss") or m["gloss"], m.get("role") or "")) + "~" + sent)
            line(c["guid"], "X", 0, 0, 0, "", _occ(con, [m["id"] for m in ms]), c["kind"], ",".join(str(m["id"]) for m in ms), SEP.join(parts), "", "", "", "")
            n += 1
    with open(root / "sources.tsv", "w", encoding="utf-8", newline="\n") as f:
        for s in con.execute("SELECT * FROM sources WHERE status='done' ORDER BY id"):
            total, fixed = 0, 0.0
            for r in con.execute("""SELECT i.id, SUM(o.n) AS n, m.stability, m.last_review FROM occ o JOIN items i ON i.id=o.item_id
                                    LEFT JOIN memory m ON m.item_id=i.id AND m.skill=i.kind
                                    WHERE o.source_id=? AND i.kind='word' AND i.band<>'suspended' GROUP BY i.id""", (s["id"],)):
                total += r["n"]
                if r["id"] not in with_card:       # no card on the device: its share of "readable" is fixed at export
                    fixed += r["n"] * memory.recall(r["stability"], r["last_review"], now)
            added = analyze.normalise_score(json.loads(s["added_score"])) if s["added_score"] else None
            started = con.execute("""SELECT SUM(i.band<>'new'), COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id
                                     WHERE c.source_id=? AND c.kind IN ('word','colloc')""", (s["id"],)).fetchone()
            f.write("\t".join(str(x) for x in (s["id"], s["priority"] or 2, _clean(s["title"]), total, round(fixed * 1000),
                                                round((added or {}).get("readable", 0) * 10), started[0] or 0, started[1] or 0,
                                                SEP.join(_clean(t) for t in db.tags_of(con, s["id"])), _clean(s["series"]))) + "\n")
    order = _new_order(con, is_new, say_cards)
    after = len(order)
    for rec in index:                                   # contrast cards come after every other new card
        if rec[0] in card_id:
            rec[10] = order.get(card_id[rec[0]], 0)
        else:
            after += 1
            rec[10] = after
    write_index(root, index, states, state_lines)
    (root / "lists.tsv").write_text("".join(n + "\n" for n in lookup_lists(con)), encoding="utf-8")
    write_grammar(con, root)
    write_phrases(con, root)
    write_reader_link(con, root)
    write_big(con, root, large)
    write_big(con, root, large, BIG_FRONT_EM, "big2.bin")
    (root / "deck.ini").write_text("\n".join(f"{k}={v}" for k, v in dict(
        format=FORMAT, written_day=day(now), cards=n, log_lines=int(db.setting(con, "device_log_lines") or 0),
        marks_lines=int(db.setting(con, "device_marks_lines") or 0),
        daily_new=int(db.setting(con, "daily_budget") or 15),
        more_new=db.setting(con, "more_new") or "once", more_count=5,
        contrast_when=db.setting(con, "contrast_when") or "mixup", retention=f"{retention(con):.2f}",
        profile=config.profile(), profile_id=profile_id(con)).items()) + "\n", encoding="utf-8")
    return root.parent


# ---- what comes back from the device ---------------------------------------------------------------
LOG = "sumitsubo/log/events.csv"


def _noon(d: int) -> float:
    """Local noon of a device day, as a timestamp."""
    return time.mktime(time.gmtime(d * 86400)[:3] + (12, 0, 0, 0, 0, -1))


def read_log(con, text: str) -> dict:
    """Take in the device's log (every verdict and mark, in order). The whole log is replayed each
    time from the states the cards were written with, exactly as the device does, so reading it
    twice changes nothing. Returns what was found."""
    import datetime as dt  # noqa: PLC0415

    from fsrs import Card, Rating, Scheduler, State  # noqa: PLC0415
    tables(con)
    lines = text.splitlines()
    handled = int(db.setting(con, "device_log_lines") or 0)      # marks on sentences are resolved once, against the deck they were made on
    if handled > len(lines):
        handled = 0                         # a shorter log is another log (a new card, a reset): all of it is new
    sch = _scheduler(con)
    at = lambda d: dt.datetime(1970, 1, 1, 12, tzinfo=dt.timezone.utc) + dt.timedelta(days=d)   # noqa: E731
    cards, stats = {}, dict(reviews=0, cards=0, unknown=0, suspended=0, known=0, bad=0, contrast=0, last_day=0, say=0, unsay=0)
    marks, says = [], []
    per_day: dict = {}
    for number, line in enumerate(lines):
        c = line.strip().split(",")
        if len(c) < 3 or not c[0].isdigit():
            continue
        d, guid, what = int(c[0]), c[1], c[2]
        row = con.execute("SELECT * FROM device_cards WHERE guid=?", (guid,)).fetchone()
        if not row:
            x = con.execute("SELECT id FROM contrasts WHERE guid=?", (guid,)).fetchone()
            if not x:
                stats["unknown"] += 1      # a card from a deck this program did not write, or a contrast card since removed
                continue
            row = dict(contrast=x["id"], seed="", item_id=None, skill=None, sentences="")
        if guid not in cards:
            card = Card()
            if row["seed"]:
                st, df, last, due = row["seed"].split(",")
                card = Card(state=State.Review, step=None, stability=float(st), difficulty=float(df), last_review=at(int(last)), due=at(int(due)))
            cards[guid] = [card, row, 0]            # the card, its record, verdicts that stand
        entry = cards[guid]
        if what in ("1", "2", "3", "4"):
            entry[0], _ = sch.review_card(entry[0], Rating(int(what)), at(d))
            entry[2] += 1
            per_day[d] = per_day.get(d, 0) + 1
            stats["reviews"] += 1
            stats["last_day"] = max(stats["last_day"], d)
        elif what == "undo" and len(c) >= 7:
            st, df, last, due = float(c[3]), float(c[4]), int(c[5]), int(c[6])
            entry[0] = Card(state=State.Review, step=None, stability=st, difficulty=df, last_review=at(last), due=at(due)) if st > 0 else Card()
            entry[2] = max(0, entry[2] - 1)                    # a take-back cancels the verdict before it
        elif what in ("suspend", "known") and row["item_id"] and row["skill"] != "produce":   # of a "say it" card they would speak of reading the word
            marks.append((row["item_id"], what))
        elif what in ("say", "unsay") and row["item_id"] and number >= handled:      # once: the desktop may have changed its mind since
            says.append((row["item_id"], what))
        elif what == "bad" and len(c) >= 4 and number >= handled and c[3].isdigit():
            ids = [int(x) for x in (row["sentences"] or "").split(",") if x]
            s = con.execute("SELECT source_id, text FROM sentences WHERE id=?", (ids[int(c[3])],)).fetchone() if int(c[3]) < len(ids) else None
            if s:                          # as "Bad sentence" on the cards page: it leaves every card
                stats["bad"] += con.execute("INSERT OR IGNORE INTO rejected(source_id, text) VALUES(?,?)", (s["source_id"], s["text"])).rowcount
    con.execute("DELETE FROM memory WHERE origin='review'")
    con.execute("DELETE FROM contrast_memory")
    con.execute("DELETE FROM device_days")
    con.executemany("INSERT INTO device_days VALUES(?,?)", list(per_day.items()))
    db.set_setting(con, "device_log_lines", len(lines))
    for card, row, touched in cards.values():
        if not touched or card.stability is None:
            continue
        last, due = (card.last_review - at(0)).days, (card.due - at(0)).days
        if "contrast" in row.keys():
            con.execute("INSERT OR REPLACE INTO contrast_memory VALUES(?,?,?,?,?)",
                        (row["contrast"], float(card.stability), float(card.difficulty), _noon(last), _noon(due)))
            stats["contrast"] += 1
            continue
        con.execute("INSERT OR REPLACE INTO memory VALUES(?,?,?,?,?,?,?,?)",
                    (row["item_id"], row["skill"], "review", float(card.stability), float(card.difficulty), _noon(last), _noon(due), "review"))
        stats["cards"] += 1
    for item_id, what in marks:
        item = con.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if item:
            analyze.set_status(con, item_id, "ignored" if what == "suspend" else "known")
            stats["suspended" if what == "suspend" else "known"] += 1
    for item_id, what in says:
        say.mark(con, item_id, what == "say")
        stats[what] += 1
    analyze.rebuild_cards(con)
    return stats


# ---- words saved in the reader -----------------------------------------------------------------------
SAVED = "sentence-mining/sentences-ja.csv"       # written by Matcha's Word Lookup when you press Save
SAVED_TITLE = "Saved in the reader"


def _book_source(con, book: str):
    """The source a book of the reader belongs to, when this program already has it: by its title,
    or by the name of the file that was sent to the reader."""
    book = (book or "").strip()
    if not book:
        return None
    for r in con.execute("SELECT id, title, book FROM sources WHERE kind<>'saved' AND status='done'"):
        names = {r["title"] or "", Path(r["book"]).stem if r["book"] else ""}
        if any(n == book or n.startswith(book + "（") or n.startswith(book + " - ") or n.startswith(book + " (") for n in names if n):
            return r["id"]
    return None


def read_saved(con, text: str, engine=None) -> dict:
    """Take in the words saved from the reader's dictionary. Each is put before every other new card.
    A word saved in a book this program already has needs nothing more. For any other book, the saved
    sentences become a source of their own, named after the book, so the word gets its card there.
    Rows are taken in once; engine() returns (dictionary, parser) and is only called when needed."""
    import csv  # noqa: PLC0415
    import html  # noqa: PLC0415
    import re  # noqa: PLC0415

    from . import ingest  # noqa: PLC0415
    tables(con)
    new = []
    for row in csv.reader(l for l in text.splitlines(keepends=True) if not l.startswith("#")):
        if len(row) < 8 or not row[1].strip():
            continue
        guid, word, reading, sentence, book, date = row[0], row[1].strip(), row[2].strip(), row[3], row[5].strip(), row[7]
        sentence = " ".join(html.unescape(re.sub(r"<[^>]+>", "", sentence)).split())
        if con.execute("INSERT OR IGNORE INTO saved VALUES(?,?,?,?,?,?,?)", (guid, word, reading, sentence, book, date, db.now())).rowcount:
            new.append((word, reading, book))
    old = con.execute("SELECT id FROM sources WHERE kind='saved' AND origin=?", (SAVED,)).fetchall()      # the one catch-all source of 0.6 and 0.7
    stats = dict(saved=len(new), moved=0, added=0, books=0)
    if not new and not old:
        return stats
    before = {(w, r): _item_with_card(con, w, r) for w, r, _ in new}
    books = {b for _, _, b in new}
    if old:                                         # split it by book
        for r in old:
            ingest.delete_source(con, r["id"])
        books = {r[0] for r in con.execute("SELECT DISTINCT book FROM saved")}
    todo = []
    for book in sorted(books):
        if _book_source(con, book) or not con.execute("SELECT 1 FROM saved WHERE book=? AND sentence<>''", (book,)).fetchone():
            continue                                # a book this program has: its words have their cards already
        origin = "saved:" + book
        src = con.execute("SELECT id FROM sources WHERE kind='saved' AND origin=?", (origin,)).fetchone()
        todo.append(src["id"] if src else con.execute(
            "INSERT INTO sources(kind, title, origin, status, added, options, priority) VALUES('saved',?,?,?,?,'{}',1)",
            (book or SAVED_TITLE, origin, "queued", db.now())).lastrowid)
    if todo and engine:
        con.commit()                                # a source is read on its own connections
        dic, parser = engine()
        for sid in todo:
            ingest.process(sid, dic, parser)
        stats["books"] = len(todo)
    for w, r, _ in new:
        item = _item_with_card(con, w, r)
        if item:
            con.execute("INSERT OR REPLACE INTO wanted VALUES(?,?)", (item, db.now()))
            stats["moved" if before[(w, r)] else "added"] += 1
    return stats


def _item_with_card(con, word: str, reading: str) -> int | None:
    from .dictdata import hira  # noqa: PLC0415
    rows = con.execute("""SELECT i.id, i.reading FROM items i WHERE i.kind='word' AND i.lemma=?
                          AND EXISTS(SELECT 1 FROM cards c WHERE c.item_id=i.id)""", (word,)).fetchall()
    rows.sort(key=lambda r: hira(r["reading"] or "") != hira(reading or ""))
    return rows[0]["id"] if rows else None


# ---- a new card ---------------------------------------------------------------------------------------
ASSETS = "https://github.com/eszter007/matcha-reader-assets/releases/download/"
PACKS = (   # name, address, the folder it adds to the card, a file that shows it is there, what it is for
    ("dictionary", ASSETS + "dictionaries-2.0/japanese-dictionaries.zip", "dictionaries", "dictionaries/jp/vocab.dat",
     "the Japanese dictionary for Word Lookup in the reader (about 130 MB on the card)"),
    ("fonts", ASSETS + "fonts-2.0/japanese-fonts.zip", "fonts", None,
     "the Japanese fonts, for good-looking text and rare kanji (about 95 MB)"),
)


def settle(card: Path, say=lambda s: None) -> None:
    """Make sure what was written has reached the card. A computer keeps writes to a card in memory
    for a while (half a minute, on an exFAT card under Linux); a card taken out before then has the
    files' names and none of their contents."""
    import os  # noqa: PLC0415
    try:
        os.sync()
    except AttributeError:      # Windows writes removable drives through
        return
    say("All of it has reached the card. Eject it before you take it out.")


def _whole(folder: Path) -> bool:
    """A folder that is there with its files, none of them empty."""
    files = [f for f in folder.rglob("*") if f.is_file()] if folder.is_dir() else []
    return bool(files) and all(f.stat().st_size for f in files)


def _crc(path: Path) -> int:
    import zlib  # noqa: PLC0415
    crc = 0
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def card_setup(con, card: Path, say=print, fonts: bool = True, get=None, force: bool = False, source: Path | None = None,
               repair: bool = False) -> Path:
    """Put on a card what a Sumitsubo Reader needs once: Matcha's Japanese dictionary and fonts (from
    Matcha's own release files), and the deck. What is there already is left alone. With `source`,
    another card or a copy of one, the dictionary and fonts are copied from there instead of downloaded.
    repair: every file of the dictionary and fonts is compared with the release's, contents and all,
    and written again where it differs: for a card that was taken out while it was being written."""
    import shutil  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415
    import zipfile  # noqa: PLC0415
    card = Path(card).expanduser()
    card.mkdir(parents=True, exist_ok=True)
    check_owner(con, _deck_ini(card), force)
    write_lookup(card, say, con=con)
    if source is not None:
        source = Path(source).expanduser()
        if not source.is_dir():
            raise FileNotFoundError(f"There is no folder {source}.")
        if source.resolve() == card.resolve():
            raise ValueError("The folder to copy from is the card itself.")

    def fetch(url: str, dest: Path):
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Sumitsubo"}), timeout=120) as r, open(dest, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
    for name, url, folder, proof, what in PACKS:
        if name == "fonts" and not fonts:
            continue
        there = (card / proof).exists() if proof else (card / folder).is_dir() and any((card / folder).iterdir())
        if there and not _whole(card / folder):
            say(f"{folder} on the card has empty files (a card taken out too soon): writing it again.")
            there = False
        if there and not repair:
            say(f"Already on the card: {what.split(',')[0].split(' (')[0]}.")
            continue
        if source is not None and not repair and ((source / proof).exists() if proof else (source / folder).is_dir() and any((source / folder).iterdir())):
            shutil.copytree(source / folder, card / folder, dirs_exist_ok=True)
            say(f"Copied {folder} from {source}.")
            continue
        z = config.shared_dir() / "downloads" / url.rsplit("/", 1)[1]
        if not z.exists():
            say(f"Downloading {what} ...")
            part = z.with_suffix(".part")
            (get or fetch)(url, part)
            part.replace(z)
        n = 0
        with zipfile.ZipFile(z) as zf:
            for info in zf.infolist():
                target = (card / info.filename).resolve()
                if info.is_dir() or not info.filename.startswith(folder + "/") or card.resolve() not in target.parents:
                    continue                    # only that folder, and nothing that would land outside the card
                if repair and target.is_file() and target.stat().st_size == info.file_size and _crc(target) == info.CRC:
                    continue                    # this one is as it should be
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    while chunk := src.read(1 << 20):
                        out.write(chunk)
                n += 1
        say(f"Every file of {folder} on the card is sound." if repair and not n else f"Copied {n} files to {card / folder}.")
    out = write(con, card)
    say(f"Wrote the deck to {out}.")
    settle(card, say)
    return card


BOOKS = "Books"         # where books for the reader's library go on the card


def books(con) -> list[Path]:
    """The files of the sources marked "send to the reader"."""
    out = []
    for r in con.execute("SELECT book FROM sources WHERE to_reader=1 AND book IS NOT NULL AND status='done' ORDER BY id"):
        p = config.resolve(r["book"])
        if p and p.exists() and p.name not in {q.name for q in out}:
            out.append(p)
    return out


def keep_log(text: str) -> str:
    """A copy of the device's log stays here: an export to Anki takes the review history from it."""
    try:
        (config.data_dir() / "device-log.csv").write_text(text, encoding="utf-8")
    except OSError:
        pass
    return text


def history(con) -> dict:
    """Every review made on the device, from the kept log: {card guid: [(day, rating, days to the next review)]}.
    A verdict that was taken back is left out."""
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415

    from fsrs import Card, Rating, Scheduler, State  # noqa: PLC0415
    p = config.data_dir() / "device-log.csv"
    if not p.exists():
        return {}
    tables(con)
    sched = _scheduler(con)
    at = lambda d: datetime.fromtimestamp(d * 86400 + 43200, timezone.utc)  # noqa: E731
    cards, out = {}, {}

    def start(guid):
        row = con.execute("SELECT seed FROM device_cards WHERE guid=?", (guid,)).fetchone()
        seed = (row["seed"] if row else "") or ""
        if not seed:
            return Card()
        st, df, last, due = seed.split(",")
        return Card(state=State.Review, stability=float(st), difficulty=float(df), last_review=at(int(last)), due=at(int(due)))

    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        c = line.strip().split(",")
        if len(c) < 3 or not c[0].isdigit():
            continue
        d, guid = int(c[0]), c[1]
        if c[2] in ("1", "2", "3", "4"):
            if guid not in cards:
                cards[guid] = start(guid)
            cards[guid], _ = sched.review_card(cards[guid], Rating(int(c[2])), at(d))
            out.setdefault(guid, []).append((d, int(c[2]), max(1, (cards[guid].due - at(d)).days)))
        elif c[2] == "undo" and out.get(guid):
            out[guid].pop()
            card = start(guid)                      # its state again, from what remains
            for dd, rr, _ in out[guid]:
                card, _ = sched.review_card(card, Rating(rr), at(dd))
            cards[guid] = card
    return {g: h for g, h in out.items() if h}


def told(st: dict | None, saved: dict | None) -> list[str]:
    """What a sync took in, in words."""
    out = []
    if st:
        extra = [f"{st['contrast']} contrast cards" if st["contrast"] else "", f"{st['suspended']} suspended" if st["suspended"] else "",
                 f"{st['known']} marked known" if st["known"] else "", f"{st['bad']} sentences marked bad and taken off their cards" if st["bad"] else "",
                 f"{st['say']} marked as words to say" if st.get("say") else "", f"{st['unsay']} no longer to say" if st.get("unsay") else "",
                 f"{st['unknown']} lines were for cards no longer here" if st["unknown"] else ""]
        out.append(f"Took in {st['reviews']} reviews of {st['cards']} cards from the device" + "".join("; " + e for e in extra if e) + ".")
    else:
        out.append("No reviews on the device yet.")
    if saved and saved["saved"]:
        out.append(f"{saved['saved']} words saved in the reader: {saved['moved']} had a card and now come first, "
                   f"{saved['added']} got a card from their sentence" + (f" ({saved['books']} books added as sources)" if saved.get("books") else "") +
                   (f", {saved['saved'] - saved['moved'] - saved['added']} are not in the dictionary" if saved["saved"] - saved["moved"] - saved["added"] else "") + ".")
    return out


def _deck_ini(card: Path) -> str | None:
    f = card / "sumitsubo" / "deck" / "deck.ini"
    return f.read_text(encoding="utf-8", errors="replace") if f.exists() else None


def sync_folder(con, card: Path, say=lambda s: None, engine=None, force: bool = False) -> tuple[dict | None, Path]:
    """A card (or a copy of one) in a folder: take in its log and the words saved in the reader, then
    write the deck and copy the books that are not there yet."""
    import shutil  # noqa: PLC0415
    check_owner(con, _deck_ini(card), force)
    write_lookup(card, say, con=con)
    asked = card / MARKS
    for line in told_marks(read_marks(con, asked.read_text(encoding="utf-8", errors="replace")) if asked.exists() else None):
        say(line)
    log = card / LOG
    stats = read_log(con, keep_log(log.read_text(encoding="utf-8", errors="replace"))) if log.exists() else None
    words = card / SAVED
    saved = read_saved(con, words.read_text(encoding="utf-8", errors="replace"), engine) if words.exists() else None
    for line in told(stats, saved):
        say(line)
    out = write(con, card)
    for b in books(con):
        dest = card / BOOKS / b.name
        if not dest.exists() or dest.stat().st_size != b.stat().st_size:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(b, dest)
            say(f"Copied {b.name} to the library ({b.stat().st_size // 1024} KB).")
    say(f"Wrote the deck to {out}.")
    settle(card, say)
    return stats, out


def _http(url: str, data: bytes | None = None, headers: dict | None = None, timeout: int = 60) -> bytes:
    import urllib.request  # noqa: PLC0415
    req = urllib.request.Request(url, data=data, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))       # the device is on the local network
    with opener.open(req, timeout=timeout) as r:
        return r.read()


def sync_wifi(con, base: str = "http://sumitsubo.local", say=print, engine=None, force: bool = False) -> dict | None:
    """Over Wi-Fi, with the device on its File Transfer screen: fetch the log, take it in, send the
    deck. Uses the web server Matcha already has (docs/webserver-endpoints.md there)."""
    import tempfile  # noqa: PLC0415
    import urllib.error  # noqa: PLC0415
    import urllib.parse  # noqa: PLC0415
    import uuid  # noqa: PLC0415
    base = base.rstrip("/")
    status = json.loads(_http(base + "/api/status", timeout=10))
    say(f"Found a device: {status.get('device', '?')}, firmware {status.get('version', '?')}.")
    try:
        check_owner(con, _http(base + "/download?path=" + urllib.parse.quote("/sumitsubo/deck/deck.ini"), timeout=20).decode("utf-8", "replace"), force)
    except urllib.error.HTTPError as e:
        if e.code != 404:               # no deck there yet
            raise
    try:
        for line in told_marks(read_marks(con, _http(base + "/download?path=" + urllib.parse.quote("/" + MARKS)).decode("utf-8", "replace"))):
            say(line)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    stats = None
    try:
        text = _http(base + "/download?path=" + urllib.parse.quote("/" + LOG)).decode("utf-8", "replace")
        stats = read_log(con, keep_log(text))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    saved = None
    try:
        saved = read_saved(con, _http(base + "/download?path=" + urllib.parse.quote("/" + SAVED)).decode("utf-8", "replace"), engine)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    for line in told(stats, saved):
        say(line)
    def mkdir(parent, name):
        try:
            _http(base + "/mkdir", urllib.parse.urlencode(dict(name=name, path=parent)).encode(),
                  {"Content-Type": "application/x-www-form-urlencoded"})
        except urllib.error.HTTPError:
            pass                                  # it is there already

    def upload(f: Path, folder: str):
        boundary = uuid.uuid4().hex
        name = f.name.replace('"', "")
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + f.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        _http(base + "/upload?path=" + urllib.parse.quote(folder) + "&overwrite=1", body,
              {"Content-Type": f"multipart/form-data; boundary={boundary}"}, timeout=300)
    with tempfile.TemporaryDirectory() as tmp:
        root = write(con, Path(tmp)) / "deck"
        mkdir("/", "sumitsubo"), mkdir("/sumitsubo", "deck")
        for f in sorted(p for p in root.iterdir() if p.is_file()):
            upload(f, "/sumitsubo/deck")
            say(f"Sent {f.name} ({f.stat().st_size // 1024} KB).")
        # The grammar lists are in folders of their own. Files a deck no longer has stay on the
        # reader, where nothing refers to them.
        for folder in sorted(p for p in root.rglob("*") if p.is_dir()):
            rel = folder.relative_to(root).as_posix()
            mkdir("/sumitsubo/deck" + ("/" + str(Path(rel).parent) if "/" in rel else ""), folder.name)
            files = sorted(p for p in folder.iterdir() if p.is_file())
            for f in files:
                upload(f, "/sumitsubo/deck/" + rel)
            say(f"Sent {rel}: {len(files)} files.")
        try:                                      # the entries 0.19.0 sent as .txt: a Library showed them as books
            there = json.loads(_http(base + "/api/files?path=" + urllib.parse.quote("/sumitsubo/deck/grammar/e"), timeout=30))
            old = ["/sumitsubo/deck/grammar/e/" + e["name"] for e in there if str(e.get("name", "")).endswith(".txt")]
            if old:
                _http(base + "/delete", urllib.parse.urlencode(dict(paths=json.dumps(old))).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
        except (urllib.error.HTTPError, ValueError, TypeError, KeyError):
            pass
    try:                                          # the Dictionary's word index: large, and sent only when it has changed
        theirs = _http(base + "/download?path=" + urllib.parse.quote("/" + LOOKUP + "/version"), timeout=20).decode("utf-8", "replace").strip()
    except urllib.error.HTTPError:
        theirs = ""
    with tempfile.TemporaryDirectory() as tmp:
        write_lookup(Path(tmp), con=con)
        mine = Path(tmp) / LOOKUP
        if (mine / "version").exists() and (mine / "version").read_text(encoding="utf-8").strip() != theirs:
            mkdir("/sumitsubo", "lookup")
            say("Sending the Dictionary's word index. This takes a few minutes the first time.")
            for name in ("readings.tsv", "kanji.tsv", "kanjiinfo.tsv", "parts.bin", "version"):      # the version last: it says the rest arrived
                if (mine / name).exists():
                    upload(mine / name, "/" + LOOKUP)
    todo = books(con)
    if todo:
        mkdir("/", BOOKS)
        try:
            there = {e.get("name"): e.get("size") for e in json.loads(_http(base + "/api/files?path=/" + BOOKS, timeout=30))}
        except (urllib.error.HTTPError, ValueError):
            there = {}
        for b in todo:
            if there.get(b.name) != b.stat().st_size:
                upload(b, "/" + BOOKS)
                say(f"Sent {b.name} to the library ({b.stat().st_size // 1024} KB).")
    return stats
