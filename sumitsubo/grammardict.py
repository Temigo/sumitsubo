"""Grammar dictionaries you bring yourself, in Yomitan format.

The program's own list of patterns (data/grammar.tsv) has a line of explanation each. A grammar
dictionary says far more, and knows patterns the list does not. Such dictionaries are other
people's work and are not shipped with the program; one you have (a zip made for Yomitan, or the
folder it unpacks to) is read here and kept in your own data folder. Then:

  - a pattern of the list shows what your dictionaries say about it (links);
  - headwords of your dictionaries that the list lacks, and that your sources use, are offered
    as candidates, and one click adds a candidate to a list of your own (adopt), which is then
    found in your sources like any other pattern.

A Yomitan term bank is a list of entries [headword, reading, tags, rules, score, glossary, ...],
the glossary being text or a tree of "structured content". Headwords are plain forms (において,
ざるを得ない), which is what makes the matching here possible.
"""
import hashlib
import json
import re
import zipfile
from functools import lru_cache
from pathlib import Path

from . import config, patterns

SHORTEST = 3          # characters a headword needs to be offered as a candidate (shorter ones turn up everywhere)
_PREFIXES = ("", "する", "した", "高い", "研究", "の", "ある", "だ", "な", "行い", "見て", "多けれ")   # what a pattern may need before it to be recognised


def folder() -> Path:
    d = config.data_dir() / "grammar-dicts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _text(node) -> str:
    """Plain text of a glossary item, line breaks kept. Pictures and link addresses are left out."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_text(x) for x in node)
    if isinstance(node, dict):
        if node.get("tag") == "img" or node.get("type") == "image":
            return ""
        inner = _text(node.get("content") or node.get("text") or "")
        return inner + "\n" if node.get("tag") in ("br", "div", "p", "li", "tr") else inner
    return ""


def _tidy(text: str) -> str:
    text = re.sub(r"[ \t\u3000]+\n", "\n", text.replace("\r", ""))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def head_of(raw: str) -> str:
    """A headword as it is written in a sentence: without the 〜 and the dots dictionaries put around it."""
    return re.sub(r"^[〜～・\s]+|[〜～\s]+$", "", raw or "")


def read(path) -> tuple[dict, list]:
    """A Yomitan dictionary, from its zip or from the folder it unpacks to: (its index, its entries
    as [headword, reading, text, tag]). Raises ValueError when it is not one."""
    path = Path(path)
    if path.is_dir():
        names = sorted(p.name for p in path.iterdir())

        def load(name):
            return json.loads((path / name).read_text(encoding="utf-8"))
    elif zipfile.is_zipfile(path):
        z = zipfile.ZipFile(path)
        inside = {Path(n).name: n for n in z.namelist()}      # some zips hold everything in one folder
        names = sorted(inside)

        def load(name):
            return json.loads(z.read(inside[name]).decode("utf-8"))
    else:
        raise ValueError("not a Yomitan dictionary: a zip, or the folder with index.json and term_bank_1.json")
    banks = [n for n in names if re.fullmatch(r"term_bank_\d+\.json", n)]
    if "index.json" not in names or not banks:
        raise ValueError("not a Yomitan dictionary: index.json or term_bank_1.json is missing")
    index = load("index.json")
    entries = []
    for name in sorted(banks, key=lambda n: int(re.search(r"\d+", n).group())):
        for e in load(name):
            if not isinstance(e, list) or len(e) < 6 or not e[0]:
                continue
            body = _tidy("\n\n".join(filter(None, (_text(g) for g in (e[5] if isinstance(e[5], list) else [e[5]])))))
            if body:
                entries.append([head_of(e[0]), e[1] or "", body, e[7] if len(e) > 7 and isinstance(e[7], str) else ""])
    if not entries:
        raise ValueError("this dictionary has no entries with text")
    return index, entries


def add(path) -> tuple[str, int]:
    """Read a dictionary and keep it in your data folder. Returns its title and how many entries it has.
    A dictionary of the same title is replaced."""
    index, entries = read(path)
    title = str(index.get("title") or Path(path).stem).strip()
    name = hashlib.sha1(title.encode("utf-8")).hexdigest()[:10] + ".json"
    (folder() / name).write_text(json.dumps(dict(title=title, revision=str(index.get("revision") or ""), attribution=str(index.get("attribution") or ""),
                                                 entries=entries), ensure_ascii=False), encoding="utf-8")
    return title, len(entries)


def remove(title: str) -> bool:
    for f in folder().glob("*.json"):
        if json.loads(f.read_text(encoding="utf-8")).get("title") == title:
            f.unlink()
            return True
    return False


def _stamp() -> tuple:
    return tuple(sorted((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in folder().glob("*.json")))


@lru_cache(maxsize=2)
def _loaded(stamp: tuple, where: str) -> list:
    return sorted((json.loads((Path(where) / name).read_text(encoding="utf-8")) for name, _, _ in stamp), key=lambda d: d["title"])


def loaded() -> list[dict]:
    """Your grammar dictionaries: dict(title, revision, attribution, entries)."""
    return _loaded(_stamp(), str(folder()))


def meaning(text: str) -> str:
    """A line saying what an entry means: the first line under a heading 意味 (or meaning), else its
    first line that is not a heading. Dictionaries differ; this is a guess that suits most."""
    lines = [x.strip() for x in text.splitlines()]
    for n, line in enumerate(lines):
        if re.search(r"意味|meaning", line, re.I) and len(line) < 16:
            for nxt in lines[n + 1:n + 4]:
                if nxt and not re.match(r"[\[【]", nxt):
                    return nxt[:160]
    for line in lines:
        if line and not re.match(r"[\[【]|文法項目", line) and "｜" not in line:
            return line[:160]
    return ""


def _forms(shown: str) -> set:
    return {head_of(x) for x in re.split(r"[/／、（）()]", shown) if head_of(x)}


def covers(p, head: str) -> bool:
    """Does a pattern of the list stand for this headword? Yes when the headword is one of the forms
    the pattern is shown as, or when the pattern's expression finds most of the headword, alone
    or after a word such as a pattern may need before it."""
    if not head:
        return False
    if head in _forms(p.shown):
        return True
    for pre in _PREFIXES:
        m = patterns.match(p.rx, pre + head)
        if m:
            inside = sum(max(0, min(b, len(pre) + len(head)) - max(a, len(pre))) for a, b in m[2])
            if inside * 10 >= len(head) * 7:
                return True
    return False


@lru_cache(maxsize=2)
def _linked(stamp: tuple, version: str, where: str) -> tuple[dict, list]:
    by_pattern, free = {}, []
    pats = list(patterns.grammar().values())
    for d in _loaded(stamp, where):
        for head, reading, text, tag in d["entries"]:
            found = [p.id for p in pats if covers(p, head)]
            for pid in found:
                by_pattern.setdefault(pid, []).append(dict(title=d["title"], head=head, tag=tag, text=text))
            if not found:
                free.append(dict(title=d["title"], head=head, reading=reading, tag=tag, text=text))
    return by_pattern, free


def links() -> dict:
    """{pattern id: [dict(title, head, tag, text), ...]}: what your dictionaries say about each pattern of the list."""
    return _linked(_stamp(), patterns.version(), str(folder()))[0]


def candidates(con, limit: int = 200) -> list[dict]:
    """Headwords of your dictionaries that no pattern of the list stands for, and that your sources
    use, the most used first: dict(head, title, tag, n, meaning, text). Counted as plain text, so
    a headword that is also an ordinary string of characters is counted too often."""
    free = _linked(_stamp(), patterns.version(), str(folder()))[1]
    if not free:
        return []
    everything = "\n".join(r[0] for r in con.execute("SELECT text FROM sentences"))
    seen, out = set(), []
    for e in free:
        if len(e["head"]) < SHORTEST or e["head"] in seen:
            continue
        seen.add(e["head"])
        n = everything.count(e["head"])
        if n:
            out.append(dict(e, n=n, meaning=meaning(e["text"])))
    out.sort(key=lambda e: (-n_weight(e), e["head"]))
    return out[:limit]


def n_weight(e: dict) -> float:
    """Longer headwords first among equals: they are less likely to be found by accident."""
    return e["n"] * (1 + min(len(e["head"]), 8) / 8)


def adopt(head: str, title: str | None = None, register: str = "neutral") -> str | None:
    """Add a headword of your dictionaries to your own list of patterns, with the line your
    dictionary gives for its meaning. Returns the new pattern's id, or None when no dictionary has
    the headword. Your list is a file in your data folder (patterns.custom_path)."""
    entry = next((e for d in loaded() if title in (None, d["title"]) for e in d["entries"] if e[0] == head), None)
    if not entry:
        return None
    pid = "my_" + hashlib.sha1(head.encode("utf-8")).hexdigest()[:8]
    if pid in patterns.grammar():
        return pid
    line = "\t".join((pid, "〜" + head, re.escape(head), register if register in patterns.REGISTERS else "neutral",
                      (meaning(entry[2]) or head).replace("\t", " "), ""))
    with open(patterns.custom_path(), "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")
    return pid


def drop(pid: str) -> bool:
    """Take a pattern off your own list again."""
    p = patterns.custom_path()
    if not p.exists():
        return False
    lines = p.read_text(encoding="utf-8").splitlines()
    kept = [x for x in lines if x.split("\t")[0] != pid]
    p.write_text("".join(x + "\n" for x in kept), encoding="utf-8")
    return len(kept) != len(lines)
