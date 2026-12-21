"""Grammar patterns and set phrases, found in the sentences of your sources.

Two lists come with the program, in data/:

  grammar.tsv   patterns of written and formally spoken Japanese (〜において, 〜ものの, 〜ば〜ほど),
                each with a line of explanation and its register. A source's grammar list says which
                of them it uses, how often, and shows them in its own sentences. A pattern you pin
                becomes a card.
  phrases.tsv   set phrases of talks (次に〜について説明します), grouped by the job each does
                ("Move on to the next topic."). A phrase you mark as one to say gets a "say it" card
                that asks with the job (say.py).

Both are matched with regular expressions on the text of a sentence, which needs no parser and is
quick, and is sometimes wrong: a pattern can be found where the same characters mean something
else. The lists are written to keep that rare, and their tests check each line against an example.

Where each one is found is kept in the table `hits`, per sentence; scan() brings it up to date for
the sources that changed or when the lists do.
"""
import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import config, db

DATA = Path(__file__).parent / "data"
VE = "(?:します|いたします|致します|させていただきます|したいと思います|していきます|していきたいと思います|させていただきたいと思います)"
REGISTERS = ("written", "formal", "spoken", "keigo", "neutral")
SHOWN = 3         # sentences shown with a pattern in a source's list
G, P = "g", "p"   # hits.kind: a grammar pattern, a phrase


@dataclass(frozen=True)
class Pattern:
    id: str
    shown: str
    rx: re.Pattern
    register: str
    text: str
    example: str
    mine: bool = False        # from your own list (custom_path), not the program's


@dataclass(frozen=True)
class Phrase:
    id: str
    job: str
    shown: str
    rx: re.Pattern
    example: str


@dataclass(frozen=True)
class Job:
    id: str
    name: str
    prompt: str


def _lines(name: str):
    for line in (DATA / name).read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            yield [c.strip() for c in line.split("\t")]


def _rx(source: str) -> re.Pattern:
    return re.compile(source.replace("VE", VE))


def custom_path() -> Path:
    """Your own list of patterns, in your data folder: the same columns as grammar.tsv, the example
    optional. grammardict.adopt writes to it; it can also be edited by hand."""
    return config.data_dir() / "grammar-custom.tsv"


def _custom_stamp():
    p = custom_path()
    return (str(p), p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None


@lru_cache(maxsize=1)
def _builtin() -> dict:
    out = {}
    for c in _lines("grammar.tsv"):
        if len(c) != 6 or c[3] not in REGISTERS or c[0] in out:
            raise ValueError(f"grammar.tsv: a line needs six columns, a known register and its own id: {c[:2]}")
        out[c[0]] = Pattern(c[0], c[1], _rx(c[2]), c[3], c[4], c[5])
    return out


@lru_cache(maxsize=4)
def _grammar(stamp) -> dict:
    out = dict(_builtin())
    if stamp:
        for line in Path(stamp[0]).read_text(encoding="utf-8").splitlines():
            c = [x.strip() for x in line.split("\t")] + [""]
            if line.startswith("#") or len(c) < 6 or not c[0] or c[0] in out or c[3] not in REGISTERS:
                continue                          # a line of your own that will not do is passed over, not fatal
            try:
                out[c[0]] = Pattern(c[0], c[1], _rx(c[2]), c[3], c[4], c[5], True)
            except re.error:
                continue
    return out


def grammar() -> dict:
    """Every pattern: the program's list, then your own."""
    return _grammar(_custom_stamp())


@lru_cache(maxsize=1)
def _phrases() -> tuple[dict, dict]:
    jobs, out = {}, {}
    for c in _lines("phrases.tsv"):
        if c[0] == "@job":
            if len(c) != 4 or ";" in c[3] or " | " in c[3]:
                raise ValueError(f"phrases.tsv: a job needs an id, a name and a prompt without semicolon: {c}")
            jobs[c[1]] = Job(c[1], c[2], c[3])
        elif len(c) != 5 or c[1] not in jobs or c[0] in out:
            raise ValueError(f"phrases.tsv: a phrase needs five columns, a job named above it and its own id: {c[:2]}")
        else:
            out[c[0]] = Phrase(c[0], c[1], c[2], _rx(c[3]), c[4])
    return jobs, out


def jobs() -> dict:
    return _phrases()[0]


def phrases() -> dict:
    return _phrases()[1]


@lru_cache(maxsize=4)
def _version(stamp) -> str:
    mine = Path(stamp[0]).read_bytes() if stamp else b""
    return hashlib.sha1((DATA / "grammar.tsv").read_bytes() + (DATA / "phrases.tsv").read_bytes() + mine).hexdigest()[:12]


def version() -> str:
    """Changes when a list does, yours included, so that the sources are looked through again."""
    return _version(_custom_stamp())


def match(rx: re.Pattern, text: str):
    """Where a pattern is in a sentence: (start, stop, the fixed parts as [(a, b), ...], how many
    times), or None. A pattern with a gap marks only its fixed parts; start and stop span them."""
    m = rx.search(text)
    if not m:
        return None
    chunks = [m.span(i) for i in range(1, (m.lastindex or 0) + 1) if m.group(i)] or [m.span()]
    chunks = sorted(c for c in chunks if c[1] > c[0])
    if not chunks:
        return None
    return chunks[0][0], chunks[-1][1], chunks, sum(1 for _ in rx.finditer(text))


# ---- the table of hits ---------------------------------------------------------------------------------
def scan(con, tell=None) -> int:
    """Look through the sentences of every source that is new, was read again, or was last looked
    through with other lists. Returns how many sources were done."""
    con.execute("DELETE FROM hits WHERE sentence_id NOT IN (SELECT id FROM sentences)")
    con.execute("DELETE FROM hits_done WHERE source_id NOT IN (SELECT id FROM sources)")
    done = dict(con.execute("SELECT source_id, mark FROM hits_done").fetchall())
    todo = []
    for s in con.execute("""SELECT s.id, COUNT(x.id) AS n, COALESCE(MAX(x.id), 0) AS top FROM sources s
                            LEFT JOIN sentences x ON x.source_id=s.id GROUP BY s.id""").fetchall():
        mark = f"{version()}:{s['n']}:{s['top']}"
        if done.get(s["id"]) != mark:
            todo.append((s["id"], mark))
    lists = [(G, p.id, p.rx) for p in grammar().values()] + [(P, p.id, p.rx) for p in phrases().values()]
    for n, (sid, mark) in enumerate(todo):
        con.execute("DELETE FROM hits WHERE source_id=?", (sid,))
        rows = []
        for x in con.execute("SELECT id, text FROM sentences WHERE source_id=?", (sid,)).fetchall():
            for kind, pid, rx in lists:
                m = match(rx, x["text"])
                if m:
                    rows.append((kind, pid, x["id"], sid, m[0], m[1], ",".join(f"{a}-{b}" for a, b in m[2]), m[3]))
        con.executemany("INSERT OR REPLACE INTO hits VALUES(?,?,?,?,?,?,?,?)", rows)
        con.execute("INSERT OR REPLACE INTO hits_done VALUES(?,?)", (sid, mark))
        if tell:
            tell(n + 1, len(todo))
    return len(todo)


def _chunks(text: str) -> list:
    return [tuple(int(v) for v in c.split("-")) for c in text.split(",") if c]


def spans(con, kind: str, pid: str) -> dict:
    """Per sentence a pattern is in: (start, stop, the fixed parts, counted from start)."""
    return {r["sentence_id"]: (r["start"], r["stop"], [(a - r["start"], b - r["start"]) for a, b in _chunks(r["chunks"])])
            for r in con.execute("SELECT * FROM hits WHERE kind=? AND pid=?", (kind, pid))}


def candidates(con, kind: str, pid: str) -> list[dict]:
    """The sentences a pattern is in, in the form analyze._pool takes (bad sentences left out)."""
    rejected = {(r[0], r[1]) for r in con.execute("SELECT source_id, text FROM rejected")}
    out = []
    for r in con.execute("""SELECT h.*, s.text, s.start AS at, s.register FROM hits h JOIN sentences s ON s.id=h.sentence_id
                            WHERE h.kind=? AND h.pid=?""", (kind, pid)):
        if (r["source_id"], r["text"]) not in rejected:
            out.append(dict(id=r["sentence_id"], source=r["source_id"], text=r["text"], audio=r["at"] is not None, unknown=0, bare=False,
                            register=r["register"], n=r["n"], surface=r["text"][r["start"]:r["stop"]],
                            hidden=sum(b - a for a, b in _chunks(r["chunks"])), gapped="," in r["chunks"]))
    return out


# ---- a source's grammar list ---------------------------------------------------------------------------
def pinned(con) -> dict:
    """{pattern id: item id} for the patterns that have a card."""
    return {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM items WHERE kind='grammar'")}


def grammar_list(con, source_id: int | None, shown: int = SHOWN) -> list[dict]:
    """The patterns a source uses (or, without a source, your whole library), the most used first:
    how often, in how many sentences and sources, up to `shown` sentences for each, cut at the
    fixed parts of the pattern, and what your grammar dictionaries say about it (more)."""
    from . import grammardict  # noqa: PLC0415
    pats, pins, out, said = grammar(), pinned(con), [], grammardict.links()
    where, args = ("AND source_id=?", (source_id,)) if source_id is not None else ("", ())
    for r in con.execute(f"""SELECT pid, SUM(n) AS n, COUNT(*) AS sentences, COUNT(DISTINCT source_id) AS sources FROM hits
                             WHERE kind=? {where} GROUP BY pid ORDER BY n DESC, pid""", (G, *args)).fetchall():
        p = pats.get(r["pid"])
        if not p:
            continue
        rows = con.execute(f"""SELECT h.sentence_id, h.start, h.stop, h.chunks, s.text FROM hits h JOIN sentences s ON s.id=h.sentence_id
                               WHERE h.kind=? AND h.pid=? {where.replace("source_id", "h.source_id")} ORDER BY ABS(LENGTH(s.text) - 30), s.id LIMIT ?""",
                           (G, p.id, *args, shown * 3)).fetchall()
        seen, sents = set(), []
        for x in rows:
            if x["text"] in seen or len(sents) >= shown:
                continue
            seen.add(x["text"])
            sents.append(dict(id=x["sentence_id"], text=x["text"], pieces=pieces(x["text"], _chunks(x["chunks"]))))
        out.append(dict(id=p.id, shown=p.shown, register=p.register, text=p.text, n=r["n"], in_sentences=r["sentences"], sources=r["sources"],
                        sentences=sents, pinned=p.id in pins, mine=p.mine, more=said.get(p.id, [])))
    return out


def pieces(text: str, chunks: list) -> list[tuple[str, bool]]:
    """A sentence cut at the fixed parts of a pattern: [(text, is it part of the pattern), ...]."""
    out, at = [], 0
    for a, b in chunks:
        if a > at:
            out.append((text[at:a], False))
        out.append((text[a:b], True))
        at = b
    if at < len(text):
        out.append((text[at:], False))
    return out


def pin(con, pid: str, on: bool = True, source_id: int | None = None) -> int | None:
    """Make a pattern a card (it becomes an item of kind 'grammar'), or take the card away again
    with what was learned of it. Returns the item's id."""
    p = grammar().get(pid)
    have = con.execute("SELECT id FROM items WHERE kind='grammar' AND key=?", (pid,)).fetchone()
    if not on:
        if have:
            for table, col in (("cards", "item_id"), ("memory", "item_id"), ("marks", "item_id"), ("items", "id")):
                con.execute(f"DELETE FROM {table} WHERE {col}=?", (have["id"],))
        return None
    if have or not p:
        return have["id"] if have else None
    return con.execute("INSERT INTO items(kind, key, lemma, reading, gloss, status, first_source, created, register) VALUES('grammar',?,?,?,?,'learning',?,?,?)",
                       (pid, p.shown, "", p.text, source_id, db.now(), p.register)).lastrowid


# ---- phrases -------------------------------------------------------------------------------------------
def phrase_item(con, pid: str, create: bool = True) -> int | None:
    """The item that stands for a phrase (kind 'phrase'; its meaning is its job's prompt)."""
    r = con.execute("SELECT id FROM items WHERE kind='phrase' AND key=?", (pid,)).fetchone()
    p = phrases().get(pid)
    if r or not create or not p:
        return r["id"] if r else None
    return con.execute("INSERT INTO items(kind, key, lemma, reading, gloss, status, created) VALUES('phrase',?,?,?,?,'learning',?)",
                       (pid, p.shown, "", jobs()[p.job].prompt, db.now())).lastrowid


def phrase_counts(con) -> dict:
    """{phrase id: (times found, in how many sources)}."""
    return {r["pid"]: (r["n"], r["sources"]) for r in con.execute(
        "SELECT pid, SUM(n) AS n, COUNT(DISTINCT source_id) AS sources FROM hits WHERE kind=? GROUP BY pid", (P,))}


def variants(con, pid: str, counts: dict | None = None) -> list[str]:
    """The other phrases that do the same job, the ones your sources use most first."""
    p = phrases().get(pid)
    if not p:
        return []
    counts = phrase_counts(con) if counts is None else counts
    others = [q for q in phrases().values() if q.job == p.job and q.id != pid]
    return [q.shown for q in sorted(others, key=lambda q: -counts.get(q.id, (0, 0))[0])]


def phrase_list(con) -> list[dict]:
    """For the Phrases page: every job with its phrases, how often your sources use each, a sentence
    of yours that does, and whether it is marked as one to say."""
    counts = phrase_counts(con)
    said = {r["key"] for r in con.execute("SELECT i.key FROM say s JOIN items i ON i.id=s.item_id WHERE s.off=0 AND i.kind='phrase'")}
    out = []
    for job in jobs().values():
        rows = []
        for p in (q for q in phrases().values() if q.job == job.id):
            x = con.execute("""SELECT s.text, h.chunks, src.title FROM hits h JOIN sentences s ON s.id=h.sentence_id LEFT JOIN sources src ON src.id=h.source_id
                               WHERE h.kind=? AND h.pid=? ORDER BY ABS(LENGTH(s.text) - 30), s.id LIMIT 1""", (P, p.id)).fetchone()
            n, sources = counts.get(p.id, (0, 0))
            rows.append(dict(id=p.id, shown=p.shown, n=n, sources=sources, said=p.id in said, example=p.example,
                             sentence=dict(pieces=pieces(x["text"], _chunks(x["chunks"])), source=x["title"] or "") if x else None))
        rows.sort(key=lambda r: -r["n"])
        out.append(dict(id=job.id, name=job.name, prompt=job.prompt, phrases=rows, n=sum(r["n"] for r in rows)))
    return out
