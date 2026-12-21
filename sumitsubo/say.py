"""Words you need to say, not only read.

Reading a word and producing it are learned separately, and practice on one carries over only in
part to the other. A word marked here gets a second card, of kind 'produce' ("Say it"): a sentence
from your sources with the word left out, its meaning as the prompt, and the Japanese to be said
aloud before the card is turned. That card has its own memory state (skill 'produce').

A word is marked by hand (the Cards page, `sumitsubo say`, a card's menu on the reader) or because
it is in the script of a talk you will give: a source marked as such marks every word in it that
your level does not cover.

Production cards cost more effort than reading cards, so they are held back in two ways, both
applied when the deck is written (for_deck):
  - a card waits until its word's reading card has been started, unless the word is in a talk you
    will give (those are needed by a date);
  - only so many are being learned at one time (the setting say_cap, 150 unless changed). A card
    that has become Mature makes room for the next.
"""
import datetime as dt
import math
import re

from . import db, memory, patterns

SHORTEST = 8          # characters a sentence must keep once the word is taken out, to be worth reading (4 around a gap)


def cap(con) -> int:
    try:
        return max(1, min(2000, int(db.setting(con, "say_cap") or 150)))
    except ValueError:
        return 150


# ---- the marks -----------------------------------------------------------------------------------------
def mark(con, item_id: int, on: bool = True, origin: str = "user") -> None:
    """Mark a word as one you need to say, or take the mark back. A mark taken back is remembered,
    so that a talk the word is in does not put it there again."""
    if on:
        con.execute("""INSERT INTO say(item_id, ts, origin, off) VALUES(?,?,?,0)
                       ON CONFLICT(item_id) DO UPDATE SET off=0, ts=CASE WHEN say.off THEN excluded.ts ELSE say.ts END""",
                    (item_id, db.now(), origin))
    else:
        con.execute("""INSERT INTO say(item_id, ts, origin, off) VALUES(?,?,?,1)
                       ON CONFLICT(item_id) DO UPDATE SET off=1""", (item_id, db.now(), origin))


def marked(con) -> set:
    return {r[0] for r in con.execute("SELECT item_id FROM say WHERE off=0")}


def find(con, word: str) -> list:
    """The word items a written form or a reading names, the ones your sources contain first."""
    return con.execute("""SELECT i.*, EXISTS(SELECT 1 FROM occ o WHERE o.item_id=i.id) AS met FROM items i
                          WHERE i.kind='word' AND (i.lemma=? OR i.reading=?) ORDER BY met DESC, i.freq IS NULL, i.freq, i.id""",
                       (word, word)).fetchall()


# ---- a talk you will give ------------------------------------------------------------------------------
def talk_items(con, source_id: int) -> list[int]:
    """The words of a talk's script that your level does not cover: the ones to be able to say."""
    level = int(db.setting(con, "level") or 0)
    return [r["id"] for r in con.execute(
        """SELECT i.id, i.level FROM occ o JOIN items i ON i.id=o.item_id
           WHERE o.source_id=? AND i.kind='word' AND i.status<>'ignored' AND i.band<>'suspended' GROUP BY i.id""", (source_id,))
        if not (level and r["level"] and r["level"] >= level)]


def talks(con) -> list:
    return con.execute("SELECT id, title, talk_date FROM sources WHERE talk=1 AND status='done' ORDER BY talk_date IS NULL, talk_date, id").fetchall()


def sync_talks(con) -> int:
    """Bring the marks that come from talks up to date. Returns how many words were newly marked."""
    live = {r["id"] for r in talks(con)}
    for r in con.execute("SELECT item_id, origin FROM say WHERE origin LIKE 'talk:%' AND off=0").fetchall():
        sid = int(r["origin"][5:]) if r["origin"][5:].isdigit() else 0
        there = con.execute("""SELECT 1 FROM occ WHERE item_id=? AND source_id=? UNION ALL
                               SELECT 1 FROM hits h JOIN items i ON i.kind='phrase' AND i.key=h.pid WHERE i.id=? AND h.kind='p' AND h.source_id=?""",
                            (r["item_id"], sid, r["item_id"], sid)).fetchone()
        if sid not in live or not there:
            con.execute("DELETE FROM say WHERE item_id=?", (r["item_id"],))      # the talk is no longer one, or no longer has the word
    n = 0
    for sid in sorted(live):
        for item_id in talk_items(con, sid):
            n += con.execute("INSERT OR IGNORE INTO say(item_id, ts, origin, off) VALUES(?,?,?,0)", (item_id, db.now(), f"talk:{sid}")).rowcount
        for r in con.execute("SELECT DISTINCT pid FROM hits WHERE kind='p' AND source_id=?", (sid,)).fetchall():    # and its set phrases
            item_id = patterns.phrase_item(con, r["pid"])
            if item_id:
                n += con.execute("INSERT OR IGNORE INTO say(item_id, ts, origin, off) VALUES(?,?,?,0)", (item_id, db.now(), f"talk:{sid}")).rowcount
    return n


def set_talk(con, source_id: int, on: bool, date: str | None = None) -> None:
    """Say that a source is the script of a talk you will give (or no longer is), with its day if known."""
    day = None
    if on and date and date.strip():
        day = dt.date.fromisoformat(date.strip()).isoformat()       # ValueError for anything that is not a date
    con.execute("UPDATE sources SET talk=?, talk_date=? WHERE id=?", (int(bool(on)), day, source_id))


def in_talks(con) -> dict:
    """Per word that a talk you will give contains: (the talk's day or a far one, minus how often it is said there)."""
    out: dict = {}
    for t in talks(con):
        for r in con.execute("""SELECT item_id, SUM(n) FROM occ WHERE source_id=? GROUP BY item_id UNION ALL
                                SELECT i.id, SUM(h.n) FROM hits h JOIN items i ON i.kind='phrase' AND i.key=h.pid
                                WHERE h.kind='p' AND h.source_id=? GROUP BY i.id""", (t["id"], t["id"])):
            key = (t["talk_date"] or "9999", -r[1])
            if r[0] not in out or key < out[r[0]]:
                out[r[0]] = key
    return out


def figures(con, source_id: int, today: dt.date | None = None) -> dict | None:
    """How much of a talk you can say: over the words marked from it, weighted by how often each is
    said in the talk, the chance of producing it today. Also how many are started, and the pace the
    day asks for."""
    s = con.execute("SELECT talk, talk_date FROM sources WHERE id=?", (source_id,)).fetchone()
    if not s or not s["talk"]:
        return None
    now, total, can, words, started, mature = db.now(), 0, 0.0, 0, 0, 0
    for r in con.execute("""SELECT SUM(o.n) AS n, m.state, m.stability, m.last_review FROM
                              (SELECT item_id, n FROM occ WHERE source_id=? UNION ALL
                               SELECT i.id, h.n FROM hits h JOIN items i ON i.kind='phrase' AND i.key=h.pid WHERE h.kind='p' AND h.source_id=?) o
                            JOIN say s ON s.item_id=o.item_id AND s.off=0 JOIN items i ON i.id=o.item_id AND i.band<>'suspended'
                            LEFT JOIN memory m ON m.item_id=o.item_id AND m.skill='produce'
                            GROUP BY o.item_id""", (source_id, source_id)):
        words += 1
        total += r["n"]
        if r["state"]:
            started += 1
            mature += memory.band(r["state"], r["stability"]) == "mature"
            can += r["n"] * memory.recall(r["stability"], r["last_review"], now)
    out = dict(words=words, started=started, mature=mature, pct=round(100 * can / total) if total else 0, date=s["talk_date"], days=None, pace=None)
    if s["talk_date"]:
        out["days"] = (dt.date.fromisoformat(s["talk_date"]) - (today or dt.date.today())).days
        if out["days"] > 0 and words > started:
            out["pace"] = math.ceil((words - started) / out["days"])
    return out


# ---- the cards -------------------------------------------------------------------------------------------
def usable(c: dict, lemma: str) -> bool:
    """Can this sentence carry a production card? Not when the word is in it twice (the second gives
    the first away), and not when too little is left to read once the word is taken out."""
    form = c.get("surface") or lemma
    hidden = c.get("hidden") or len(form)           # a phrase with a gap hides only its fixed parts,
    least = 4 if c.get("gapped") else SHORTEST      # and what stands in the gap is the best of clues
    return not c["bare"] and (c.get("n") or 1) == 1 and c["text"].count(form) == 1 and len(c["text"]) - hidden >= least


def prompt(gloss: str | None) -> str:
    """What the front of the card asks with: the first two senses, three wordings of each. Two,
    because the sense a dictionary lists first is not always the one your field uses (較正 is
    "proofreading" before it is "calibration")."""
    senses = ["; ".join(t.strip() for t in x.split(";")[:3] if t.strip()) for x in (gloss or "").split(" | ")[:2]]
    return " / ".join(x for x in senses if x)


def _terms(gloss: str | None) -> list:
    """The wordings of the first sense, plain: lower case, without what is in brackets."""
    first = (gloss or "").split(" | ")[0]
    return [t for t in (re.sub(r"\([^)]*\)", "", x).strip().lower() for x in first.split(";")[:3]) if t]


def alternatives(con):
    """A function giving, for a word, up to three other words of your sources that answer the same
    prompt (結果 and 成果 for "result"). They are listed on the back of the card, so that a reasonable
    other answer is not counted as a miss. Two words answer the same prompt when they share one of
    the wordings of their first sense; only common words are offered, those that share their first
    wording before the others, then the commonest."""
    words, by_term = {}, {}
    for r in con.execute("""SELECT i.id, i.lemma, i.reading, i.gloss, i.freq, i.level FROM items i
                            WHERE i.kind='word' AND i.status<>'ignored' AND i.band<>'suspended' AND (i.common=1 OR i.freq IS NOT NULL)
                              AND EXISTS(SELECT 1 FROM occ o WHERE o.item_id=i.id)"""):
        terms = _terms(r["gloss"])
        if terms:
            words[r["id"]] = (terms[0], (r["freq"] or 10**9, -(r["level"] or 0), r["id"]), r["lemma"], r["reading"])
            for t in terms:
                by_term.setdefault(t, set()).add(r["id"])

    def of(item_id: int, gloss: str | None) -> list[tuple[str, str]]:
        terms = _terms(gloss)
        found = {i for t in terms for i in by_term.get(t, ()) if i != item_id}
        ranked = sorted((words[i][0] not in terms[:1], words[i][1], words[i][2], words[i][3]) for i in found)
        return [(lemma, reading) for _, _, lemma, reading in ranked[:3]]
    return of


def for_deck(con, word_is_new, on_device: set) -> set:
    """The production cards the deck carries: every one a device has had before, then the others in
    turn (a talk's words first, the soonest talk and the most often said first; then in the order
    they were marked) while fewer than the cap are being learned. A word outside any talk waits
    until its reading card has been started."""
    rows = con.execute("""SELECT c.id, c.guid, c.item_id, s.ts, m.state, m.stability FROM cards c
                          JOIN say s ON s.item_id=c.item_id AND s.off=0 JOIN items i ON i.id=c.item_id
                          LEFT JOIN memory m ON m.item_id=c.item_id AND m.skill='produce'
                          WHERE c.kind='produce' AND i.band<>'suspended'""").fetchall()
    talk, limit = in_talks(con), cap(con)
    chosen, active, waiting = set(), 0, []
    for r in rows:
        if r["guid"] in on_device:
            chosen.add(r["id"])
            active += memory.band(r["state"], r["stability"]) != "mature"
        else:
            waiting.append(r)
    waiting.sort(key=lambda r: (r["item_id"] not in talk, talk.get(r["item_id"], ()), r["ts"] or 0, r["id"]))
    for r in waiting:
        if active >= limit:
            break
        if r["item_id"] in talk or not word_is_new(r["item_id"]):
            chosen.add(r["id"])
            active += 1
    return chosen


def counts(con) -> dict:
    """For the Cards page: words marked, cards made, and how they stand."""
    n = dict(marked=len(marked(con)), new=0, young=0, mature=0)
    for r in con.execute("""SELECT m.state, m.stability FROM cards c LEFT JOIN memory m ON m.item_id=c.item_id AND m.skill='produce'
                            WHERE c.kind='produce'"""):
        n[memory.band(r["state"], r["stability"])] += 1
    return n
