"""Word families: the words of your sources that are built on one block.

Technical Japanese makes its terms from a small number of productive pieces: 反射率, 透過率 and
吸収率 are a word each plus 率; 不安定 and 不連続 are 不 plus a word; 後方散乱 and 多重散乱 share
散乱. Someone who knows the subject does not need the ideas, only the labels, and a label is
cheaper to learn beside its relatives. So:

  - build() finds the families among the words your sources contain;
  - pull() lets the new cards of a family arrive close together, without giving up the order by
    frequency (a relative is only ever brought forward, and only from a short way down the queue);
  - text() is the line a card's back carries on the reader: the block and the other members.

A family needs three members. A member is a word of two parts, each of which is a word by itself
or a one-character prefix or suffix: X + 率 where X is a word, 不 + X, X + Y.
"""
import re

from . import db

MIN = 3                  # members a block needs to count as a family
WINDOW, TAKE = 120, 2    # pull(): how far down the queue a relative is looked for, and how many follow one word
SHOWN = 5                # other members named on a card
_KANJI = re.compile(r"[一-龯々]+")
_NUMBERS = set("一二三四五六七八九十百千万億兆〇零両数幾何第")


def label(block: str, shape: str) -> str:
    return "〜" + block if shape == "suffix" else block + "〜" if shape == "prefix" else block


def find(words: dict, is_word) -> dict:
    """words: {written form: item id}, the kanji words of your sources. is_word(form) says whether a
    piece is a word. Returns {(block, shape): {item ids}} for every block with MIN members."""
    fam: dict = {}
    for lemma, item in words.items():
        if not _KANJI.fullmatch(lemma) or len(lemma) < 3:
            continue
        if lemma[-1] not in _NUMBERS and is_word(lemma[:-1]):
            fam.setdefault((lemma[-1], "suffix"), set()).add(item)
        if lemma[0] not in _NUMBERS and is_word(lemma[1:]):
            fam.setdefault((lemma[0], "prefix"), set()).add(item)
        for k in range(2, len(lemma) - 1):               # two pieces of two characters or more
            head, tail = lemma[:k], lemma[k:]
            if is_word(head) and is_word(tail):
                fam.setdefault((head, "word"), set()).add(item)
                fam.setdefault((tail, "word"), set()).add(item)
    return {k: v for k, v in fam.items() if len(v) >= MIN}


def build(con, known=None, force: bool = False) -> int:
    """Work the families out again when the words of your sources have changed. known(form), when
    given, says whether a form is a dictionary word; without it only your own words count as pieces.
    Returns how many families there are."""
    rows = con.execute("""SELECT i.id, i.lemma FROM items i WHERE i.kind='word' AND i.status<>'ignored'
                          AND EXISTS(SELECT 1 FROM occ o WHERE o.item_id=i.id) ORDER BY i.id""").fetchall()
    key = f"{len(rows)}:{rows[-1]['id'] if rows else 0}:{int(known is not None)}"
    if not force and db.setting(con, "families_key") == key:
        return con.execute("SELECT COUNT(*) FROM (SELECT DISTINCT block, shape FROM families)").fetchone()[0]
    words = {r["lemma"]: r["id"] for r in rows}
    own = {r[0] for r in con.execute("SELECT lemma FROM items WHERE kind='word'")}
    seen: dict = {}

    def is_word(form: str) -> bool:
        if form not in seen:
            seen[form] = form in own or bool(known and known(form))
        return seen[form]
    fam = find(words, is_word)
    con.execute("DELETE FROM families")
    con.executemany("INSERT OR IGNORE INTO families VALUES(?,?,?)", [(b, s, i) for (b, s), ids in fam.items() for i in ids])
    db.set_setting(con, "families_key", key)
    return len(fam)


def primary(con) -> dict:
    """Per word in a family, the one family it is ordered and shown with: its smallest, which is its
    most particular (反射率 goes with the dozen words in 率, not the hundreds in 的)."""
    size = {(r[0], r[1]): r[2] for r in con.execute("SELECT block, shape, COUNT(*) FROM families GROUP BY block, shape")}
    out: dict = {}
    for r in con.execute("SELECT block, shape, item_id FROM families"):
        k = (r["block"], r["shape"])
        best = out.get(r["item_id"])
        if best is None or (size[k], k[1] != "word", k) < (size[best], best[1] != "word", best):
            out[r["item_id"]] = k
    return out


def members(con, block: str, shape: str) -> list:
    """A family's words, the ones most often met in your sources first."""
    return con.execute("""SELECT i.id, i.lemma, i.reading, i.gloss, i.band, (SELECT COALESCE(SUM(n),0) FROM occ WHERE item_id=i.id) AS n
                          FROM families f JOIN items i ON i.id=f.item_id WHERE f.block=? AND f.shape=? AND i.band<>'suspended'
                          ORDER BY n DESC, i.freq IS NULL, i.freq, i.id""", (block, shape)).fetchall()


def texts(con):
    """Two functions for the deck: for a word, and for a kanji, the line its card carries
    ("〜率: 透過率 吸収率 屈折率"), or "" when it is in no family."""
    first, cache = primary(con), {}

    def line(block: str, shape: str, but: int | None = None) -> str:
        if (block, shape) not in cache:
            cache[(block, shape)] = [(m["id"], m["lemma"]) for m in members(con, block, shape)]
        others = [lemma for i, lemma in cache[(block, shape)] if i != but][:SHOWN]
        return f"{label(block, shape)}: {' '.join(others)}" if others else ""

    def of_word(item_id: int) -> str:
        k = first.get(item_id)
        return line(k[0], k[1], item_id) if k else ""

    sizes: dict = {}
    for r in con.execute("SELECT block, shape, COUNT(*) FROM families WHERE shape<>'word' GROUP BY block, shape"):
        if r[0] not in sizes or r[2] > sizes[r[0]][1]:
            sizes[r[0]] = (r[1], r[2])

    def of_kanji(literal: str) -> str:
        return line(literal, sizes[literal][0]) if literal in sizes else ""
    return of_word, of_kanji


def pull(order: list, item_of: dict, first: dict, window: int = WINDOW, take: int = TAKE) -> list:
    """Re-order the queue of new cards so that relatives arrive together. order: card ids, soonest
    first. item_of: {card id: its word} for the cards that are words. first: primary(). After a
    word, up to `take` of its relatives that were due within the next `window` places are brought
    up to follow it. A card brought up brings none itself, so the queue moves only a little."""
    place = {c: n for n, c in enumerate(order)}
    by_family: dict = {}
    for c in order:
        k = first.get(item_of.get(c))
        if k:
            by_family.setdefault(k, []).append(c)
    out, done = [], set()
    for n, c in enumerate(order):
        if c in done:
            continue
        out.append(c)
        done.add(c)
        k = first.get(item_of.get(c))
        if not k:
            continue
        taken = 0
        for other in by_family[k]:
            if taken >= take:
                break
            if other not in done and n < place[other] <= n + window:
                out.append(other)
                done.add(other)
                taken += 1
    return out


def listing(con, limit: int = 50, offset: int = 0, q: str = "") -> tuple[list, int]:
    """Families for the page: the largest first, each with its members. q: a block or a member."""
    sql, args = "SELECT block, shape, COUNT(*) AS n FROM families", []
    if q:
        sql += """ WHERE (block, shape) IN (SELECT block, shape FROM families
                                            WHERE block=? OR item_id IN (SELECT id FROM items WHERE lemma=? OR reading=?))"""
        args = [q, q, q]
    rows = con.execute(sql + " GROUP BY block, shape ORDER BY n DESC, block", args).fetchall()
    return [dict(block=r["block"], shape=r["shape"], label=label(r["block"], r["shape"]), n=r["n"],
                 members=[dict(m) for m in members(con, r["block"], r["shape"])]) for r in rows[offset:offset + limit]], len(rows)
