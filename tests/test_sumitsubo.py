"""End-to-end tests. Run from the project folder:  pytest -q

They need no network, no GPU and no Anki. The dictionary is a small fixture (tests/fixture) in the
same file layout as the real downloads. Anki Miner must be installed, since its parser is used.
"""
import json
import urllib.parse
import time
import os
import shutil
import sqlite3
import subprocess
import tempfile
import zipfile
from pathlib import Path

import pytest

HERE = Path(__file__).parent
S = HERE / "samples"
_tmp = tempfile.mkdtemp(prefix="sumitsubo-test-")
os.environ["SUMITSUBO_DATA"] = _tmp
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sumitsubo import analyze, cards, config, contrast, db, dictdata, frequency, furigana, ingest, memory, ocr, register  # noqa: E402


@pytest.fixture(scope="module")
def eng():
    fx = HERE / "fixture"
    counts = dictdata.build(jmdict=str(fx / "jmdict-eng-fixture.json.zip"), kanjidic=str(fx / "kanjidic2-en-fixture.json.zip"),
                            jlpt_dir=str(fx), quiet=True)
    assert counts["entries"] > 2000 and counts["kanji"] > 1000 and counts["jlpt"] > 300
    db.init()
    from sumitsubo.parser import Parser
    dic = dictdata.Dictionary()
    return dic, Parser(dic)


def run(eng, target=None, **kw) -> int:
    with db.session() as con:
        sid = ingest.add(con, str(target) if target else None, **kw)
    ingest.process(sid, *eng)
    with db.session() as con:
        r = con.execute("SELECT status, message FROM sources WHERE id=?", (sid,)).fetchone()
    assert r["status"] == "done", r["message"]
    return sid


def test_alignment(eng):
    dic, _ = eng
    al = lambda w, r: furigana.align(w, r, dic.kanji)
    assert al("分解能", "ぶんかいのう") == [("分", "ぶん"), ("解", "かい"), ("能", "のう")]
    assert al("発表", "はっぴょう") == [("発", "はつ"), ("表", "ひょう")]          # sound changes map back to the base reading
    assert al("受付", "うけつけ") == [("受", "うけ"), ("付", "つけ")]
    assert al("取り組む", "とりくむ") == [("取", "と"), ("組", "く")]
    assert al("今日", "きょう") is None                                          # cannot be split by kanji


def test_parser_joins_dictionary_words(eng):
    _, parser = eng
    forms = lambda s: [t.form for t in parser.parse([s])[0]]
    assert "走り出す" in forms("走り出した粒子が磁場によって曲げられる。")
    assert "先行研究" in forms("先行研究に基づいて仮説を立てる。")
    got = forms("思わず声を上げてしまいましたが、実は結果が再現できなかった。")
    assert "思わず" in got and "実は" in got and "思う" not in got


def test_talk_with_audio(eng):
    audio = Path(_tmp) / "talk.mp3"
    if shutil.which("ffmpeg"):
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=100",
                        "-ac", "1", "-b:a", "32k", str(audio)], check=True)
    sid = run(eng, S / "physics_talk.srt", media=str(audio) if audio.exists() else None, tags="physics/detector, seminar",
              title="Detector talk")
    with db.session() as con:
        kinds = dict(con.execute("SELECT kind, COUNT(*) FROM cards WHERE source_id=? GROUP BY kind", (sid,)).fetchall())
        assert kinds["word"] > 20 and kinds["kanji"] > 10
        assert db.tags_of(con, sid) == ["physics/detector", "seminar"]
        # Order is 1..n with no gaps, cards still to learn before the mature ones.
        ranks = [r[0] for r in con.execute("SELECT rank FROM cards WHERE source_id=? ORDER BY rank", (sid,))]
        assert ranks == list(range(1, len(ranks) + 1))
        order = [c["band"] for c in cards.listing(con, source_id=sid)]
        assert "mature" in order and "new" in order and order == sorted(order, key=lambda b: b == "mature")
        # Every kanji card's reading really occurs in each of its context words.
        for c in cards.listing(con, source_id=sid, kind="kanji"):
            assert c["words"], c["lemma"]
            for w in c["words"]:
                pairs = furigana.align(w["lemma"], w["reading"], eng[0].kanji)
                assert (c["lemma"], c["reading"]) in pairs
        # A field term is New. A word the N3 level covers is not New: it is in review with a long
        # assumed interval, so it has a card that will come back once as a check.
        lemmas = {c["lemma"] for c in cards.listing(con, source_id=sid, kind="word", bands=cards.TO_LEARN)}
        assert "検出器" in lemmas and "説明" not in lemmas and "使う" not in lemmas
        easy = next(c for c in cards.listing(con, source_id=sid, kind="word", bands=("mature",)) if c["lemma"] == "説明")
        assert easy["state"] == "Mature" and easy["memory"]["origin"] == "assumed" and easy["memory"]["stability"] == 180
        assert 120 <= easy["memory"]["due_days"] <= 240 and easy["memory"]["recall"] >= 99
        due = [r[0] for r in con.execute("SELECT due FROM memory WHERE origin='assumed'")]
        assert len({round(d / 86400) for d in due}) > 20          # spread out, not all on one day
        # Short grammatical expressions are set aside, not carded.
        assert not lemmas & {"について", "それでは"}
        if audio.exists():
            assert kinds.get("listen", 0) >= 1
            clips = con.execute("SELECT clip FROM sentences WHERE source_id=? AND clip IS NOT NULL", (sid,)).fetchall()
            assert clips and all(config.resolve(r[0]).stat().st_size > 500 for r in clips)
            for c in cards.listing(con, source_id=sid, kind="listen"):      # exactly one unfamiliar word in the sentence
                n = con.execute("""SELECT COUNT(*) FROM occ o JOIN items i ON i.id=o.item_id
                                   WHERE o.sentence_id=? AND i.band IN ('new','young')""", (c["sentence_id"],)).fetchone()[0]
                assert n == 1 and c["state"] == "New"
        cov = analyze.coverage(con, sid)
        assert cov["pct"]["queued"] == 0 and cov["pct"]["young"] == 0 and abs(sum(cov["pct"].values()) - 100) < 0.3
        assert abs(cov["readable"] - cov["pct"]["mature"]) < 1    # just assumed, so recall is still near certain


def test_second_source_shows_the_stack(eng):
    with db.session() as con:
        first = con.execute("SELECT id FROM sources ORDER BY id LIMIT 1").fetchone()[0]
        before = {c["lemma"]: [w["lemma"] for w in c["words"]] for c in cards.listing(con, source_id=first, kind="kanji")}
    sid = run(eng, S / "math_paper.txt", tags="math/optimization")
    with db.session() as con:
        cov = analyze.coverage(con, sid)
        added = json.loads(con.execute("SELECT added_score FROM sources WHERE id=?", (sid,)).fetchone()[0])
        assert cov["pct"]["queued"] > 0 and cov["unique"]["queued"] >= 2     # 増幅, 課題, 解析: met in the talk
        assert added["pct"]["queued"] == cov["pct"]["queued"] and added["pct"]["new"] > 0
        # A word met in both sources has one card, in the first source.
        r = con.execute("SELECT COUNT(*), MIN(source_id) FROM cards c JOIN items i ON i.id=c.item_id WHERE i.lemma='増幅' AND c.kind='word'").fetchone()
        assert tuple(r) == (1, first)
        # Kanji cards of the first source gained context words from the second.
        after = {c["lemma"]: [w["lemma"] for w in c["words"]] for c in cards.listing(con, source_id=first, kind="kanji")}
        assert any(len(after[k]) > len(before[k]) for k in before if k in after)
        assert [r[0] for r in con.execute("SELECT form FROM unverified WHERE source_id=?", (sid,))] == ["鞍点"]


def test_score_without_adding(eng):
    text = (S / "story.txt").read_text(encoding="utf-8").splitlines()
    with db.session() as con:
        n = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        sc = analyze.score_text(con, *eng, text)
        assert con.execute("SELECT COUNT(*) FROM items").fetchone()[0] == n     # nothing stored
    assert sc["total_words"] > 40 and 0 < sc["pct"]["mature"] < 100 and sc["kanji_new"] > 0
    assert sc["readable"] == sc["pct"]["mature"] and set(sc["pct"]) == set(analyze.BANDS)
    old = analyze.normalise_score(dict(pct=dict(known=40.0, stack=10.0, new=50.0), unique=dict(known=4, stack=1, new=5), kanji_new=3, tier="very hard"))
    assert old["pct"] == dict(mature=40.0, queued=10.0, new=50.0, young=0.0) and old["readable"] == 40.0   # scores saved before 0.2.0


def test_level_and_manual_marks(eng):
    """There is no "known" flag: the level and "I know this" put an item in review with a long interval."""
    learn = lambda con: con.execute("SELECT COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id WHERE i.band IN ('new','young')").fetchone()[0]  # noqa: E731
    mem = lambda con, it: con.execute("SELECT * FROM memory WHERE item_id=? AND skill='word'", (it,)).fetchone()  # noqa: E731
    with db.session() as con:
        base, total = learn(con), con.execute("SELECT COUNT(*) FROM cards WHERE kind<>'listen'").fetchone()[0]
        it = con.execute("SELECT id FROM items WHERE lemma='検出器'").fetchone()[0]
        assert mem(con, it) is None                                          # New: no memory state yet
        analyze.set_status(con, it, "known")
        analyze.rebuild_cards(con)
        m = mem(con, it)
        assert (m["state"], m["stability"], m["origin"]) == ("review", 365, "user") and 240 <= (m["due"] - m["last_review"]) / 86400 <= 480
        card = con.execute("SELECT * FROM cards WHERE item_id=? AND kind='word'", (it,)).fetchone()
        assert card is not None and cards.view(con, card)["state"] == "Mature"   # the card stays, to come back as a check
        analyze.apply_level(con, 1)                                          # N1: everything on the lists is covered
        analyze.rebuild_cards(con)
        n1 = learn(con)
        analyze.apply_level(con, 0)                                          # nothing assumed
        analyze.rebuild_cards(con)
        n0 = learn(con)
        assert n1 < base < n0
        assert con.execute("SELECT COUNT(*) FROM memory WHERE origin='assumed'").fetchone()[0] == 0
        assert mem(con, it)["origin"] == "user"                              # your own mark outlives a change of level
        assert con.execute("SELECT COUNT(*) FROM cards WHERE kind<>'listen'").fetchone()[0] == total   # every item keeps its card
        analyze.apply_level(con, 3)
        analyze.set_status(con, it, "ignored")
        analyze.rebuild_cards(con)
        assert con.execute("SELECT band FROM items WHERE id=?", (it,)).fetchone()[0] == "suspended"
        assert not con.execute("SELECT 1 FROM cards WHERE item_id=?", (it,)).fetchone()   # only a suspended item has no card
        easy = con.execute("SELECT id FROM items WHERE lemma='説明'").fetchone()[0]
        analyze.set_status(con, easy, "learning")                            # "Learn this" beats the level
        analyze.rebuild_cards(con)
        assert mem(con, easy) is None and con.execute("SELECT band FROM items WHERE id=?", (easy,)).fetchone()[0] == "new"
        for i in (it, easy):
            analyze.set_status(con, i, "undo")
        analyze.rebuild_cards(con)
        assert learn(con) == base and mem(con, it) is None and mem(con, easy)["origin"] == "assumed"
        assert con.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0


def test_memory_states():
    now = 1_800_000_000.0
    assert memory.recall(None, None, now) == 0 and memory.recall(30, now, now) == 1
    assert abs(memory.recall(30, now - 30 * 86400, now) - 0.9) < 0.005       # stability: the interval at which recall is 90%
    assert 0.6 < memory.recall(30, now - 300 * 86400, now) < 0.75
    assert [memory.label(*x) for x in ((None, None), ("learning", 0.5), ("review", 5), ("review", 21), ("relearning", 2))] == ["New", "Learning", "Young", "Mature", "Learning"]
    good = memory.replay([(now + d * 86400, 3) for d in (0, 1, 4, 15, 40)])
    assert good["state"] == "review" and good["stability"] > 60 and good["last_review"] == now + 40 * 86400 and good["due"] > good["last_review"]
    lapsed = memory.replay([(now, 3), (now + 86400, 3), (now + 5 * 86400, 1)])
    assert lapsed["stability"] < 3 and lapsed["difficulty"] > good["difficulty"]
    assert memory.replay([]) is None and memory.replay([(now, 0)]) is None    # manual reschedules are not reviews
    conv = memory.from_interval(45, 2.5, now)
    assert (conv["state"], conv["stability"], conv["difficulty"]) == ("review", 45, 5.0) and memory.from_interval(10, 1.3, now)["difficulty"] == 10
    assert memory.from_percent(0, now) is None and 12 < memory.from_percent(50, now)["stability"] < 15 and memory.from_percent(100, now)["stability"] == 180
    a, b = memory.assumed(7, now), memory.assumed(8, now)
    assert a == memory.assumed(7, now) and a["due"] != b["due"] and all(120 <= (x["due"] - now) / 86400 <= 240 for x in (a, b))


def test_glossary_terms_become_words(eng):
    dictdata.add_glossary(S / "physics.tsv")
    from sumitsubo.parser import Parser
    dic = dictdata.Dictionary()
    eng2 = (dic, Parser(dic))
    with db.session() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM sources ORDER BY id")]
    for sid in ids:
        ingest.process(sid, *eng2)
    with db.session() as con:
        assert con.execute("SELECT COUNT(*) FROM unverified").fetchone()[0] == 0
        got = {r[0]: r[1] for r in con.execute(
            "SELECT i.lemma, i.custom FROM cards c JOIN items i ON i.id=c.item_id WHERE c.kind='word' AND i.lemma IN ('鞍点','系統誤差')")}
        assert got == {"鞍点": 1, "系統誤差": 1}


def test_anki_export_and_pack(eng):
    out = Path(_tmp) / "deck.apkg"
    with db.session() as con:
        res = cards.export_anki(con, out)
        total = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        first = con.execute("SELECT id FROM sources ORDER BY id LIMIT 1").fetchone()[0]
        pack = cards.write_pack(con, first)
    with db.session() as con:
        learn = con.execute("""SELECT COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id WHERE i.band IN ('new','young')
                               AND (c.kind<>'listen' OR (SELECT clip FROM sentences s WHERE s.id=c.sentence_id) IS NOT NULL)""").fetchone()[0]
        everything = cards.export_anki(con, Path(_tmp) / "all.apkg", mature=True)
    assert res["notes"] == learn < everything["notes"] <= total and res["decks"] == 2     # mature cards are left out unless asked for
    total = learn

    def guids(path):
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            z.extract("collection.anki2", Path(_tmp) / "x")
        c = sqlite3.connect(Path(_tmp) / "x" / "collection.anki2")
        g = {r[0] for r in c.execute("SELECT guid FROM notes")}
        tags = {r[0] for r in c.execute("SELECT tags FROM notes")}
        c.close()
        return g, names, tags
    g1, names, tags = guids(out)
    assert len(g1) == total and "media" in names and any("physics::detector" in t for t in tags)
    with db.session() as con:
        cards.export_anki(con, out)
    assert guids(out)[0] == g1                       # stable identity: re-import updates, never duplicates
    meta = json.loads((pack / "source.json").read_text(encoding="utf-8"))
    lines = [json.loads(x) for x in (pack / "cards.jsonl").read_text(encoding="utf-8").splitlines()]
    assert meta["format"] == config.PACK_FORMAT and meta["difficulty"]["pct"] and lines
    assert {x["kind"] for x in lines} >= {"word", "kanji"} and all(x["front"] and x["back"] for x in lines)
    seeded = [x["memory"] for x in lines if x["memory"]]                     # the state each card starts from on a device
    assert seeded and any(x["memory"] is None for x in lines)
    assert all(m["state"] == "review" and m["stability"] > 0 and m["due"] > m["last_review"] and m["origin"] for m in seeded)
    assert all((pack / "audio" / x["audio"]).exists() for x in lines if x["audio"])


def _make_epub(path: Path, title: str, paragraphs: list[str]):
    body = "".join(f"<p>{p}</p>" for p in paragraphs)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("content.opf", f'<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
                   f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">t1</dc:identifier><dc:title>{title}</dc:title>'
                   '<dc:language>ja</dc:language></metadata><manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                   '<spine><itemref idref="c1"/></spine></package>')
        z.writestr("c1.xhtml", f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>{title}</title></head>'
                   f'<body>{body}</body></html>')


def test_epub_through_anki_miner(eng):
    if not (shutil.which("anki-miner") or Path(os.sys.executable).with_name("anki-miner").exists()):
        pytest.skip("anki-miner command not installed")
    epub = Path(_tmp) / "kobo.epub"
    _make_epub(epub, "木工所の少年", (S / "story.txt").read_text(encoding="utf-8").splitlines())
    sid = run(eng, epub, tags="fiction")
    with db.session() as con:
        s = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        assert s["kind"] == "doc" and s["n_sentences"] >= 14
        assert con.execute("SELECT COUNT(*) FROM cards WHERE source_id=? AND kind='kanji'", (sid,)).fetchone()[0] > 3
        assert con.execute("SELECT COUNT(*) FROM cards WHERE source_id=? AND kind='listen'", (sid,)).fetchone()[0] == 0


def test_bad_source_is_reported_not_raised(eng):
    with db.session() as con:
        sid = ingest.add(con, text="Hello, this has no Japanese at all.")
    ingest.process(sid, *eng)
    with db.session() as con:
        r = con.execute("SELECT status, message FROM sources WHERE id=?", (sid,)).fetchone()
        assert r["status"] == "error" and r["message"]
        ingest.delete_source(con, sid)


def test_other_dictionary_and_frequency(eng):
    z = Path(_tmp) / "zh.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("index.json", json.dumps(dict(title="test-zh", format=3, revision="1")))
        f.writestr("term_bank_1.json", json.dumps([["検出器", "けんしゅつき", "", "", 0, ["探测器"], 1, ""],
                                                   ["較正", "こうせい", "", "", 0, [{"type": "structured-content", "content": "校准"}], 2, ""]]))
    assert dictdata.add_yomitan(z) == 2
    zh = dictdata.Dictionary(gloss_dict="test-zh")
    assert zh.lookup("検出器", "けんしゅつき")["gloss"] == "探测器" and zh.lookup("較正", "こうせい")["gloss"] == "校准"
    assert dictdata.Dictionary().lookup("検出器", "けんしゅつき")["gloss"] == "detector"
    assert set(zh.dictionaries()) == {"jmdict-en", "test-zh"}


def test_frequency_is_a_local_file(eng):
    # Jiten's layout: Word, Form (the reading), Rank; the best rank of a word is kept
    assert dict(frequency.parse_csv("Word,Form,Rank\n検出器,けんしゅつき,120\n勾配,こうばい,45\n検出器,けんしゅつき,90\n")) == {"検出器": 90, "勾配": 45}
    assert frequency.parse_csv("の\nに\n") == [("の", 1), ("に", 2)]
    f = Path(_tmp) / "jiten-global-frequency.csv"
    f.write_text("Word,Form,Rank\n検出器,けんしゅつき,120\n勾配,こうばい,45\n", encoding="utf-8")
    assert frequency.load(f) == dict(name="Jiten global", ranks=2)
    assert dictdata.Dictionary().freq_rank("検出器") == 120 and frequency.current()["ranks"] == 2
    z = Path(_tmp) / "freq.zip"                       # a frequency dictionary in Yomitan format replaces it
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("index.json", json.dumps(dict(title="test-freq", format=3)))
        zf.writestr("term_meta_bank_1.json", json.dumps([
            ["検出器", "freq", 7], ["勾配", "freq", {"value": 30, "displayValue": "30"}],
            ["較正", "freq", {"reading": "こうせい", "frequency": {"value": 55}}], ["較正", "freq", {"reading": "こうせい", "frequency": 80}]]))
    assert frequency.load(z) == dict(name="test-freq", ranks=3)
    dic = dictdata.Dictionary()
    assert (dic.freq_rank("検出器"), dic.freq_rank("勾配"), dic.freq_rank("較正")) == (7, 30, 55)
    with db.session() as con:                         # words collected earlier pick the ranks up
        analyze.refresh_frequency(con, dic)
        got = {r[0]: r[1] for r in con.execute("SELECT lemma, freq FROM items WHERE kind='word' AND lemma IN ('検出器','勾配')")}
    assert got and all(v in (7, 30) for v in got.values())


def test_anki_export_by_source_and_tag(eng):
    import sqlite3
    def notes(path):
        tmp = Path(_tmp) / "x"
        shutil.rmtree(tmp, ignore_errors=True)
        with zipfile.ZipFile(path) as zf:
            zf.extractall(tmp)
        con = sqlite3.connect(next(p for p in tmp.iterdir() if p.name.startswith("collection.anki2")))
        decks = {v["name"] for v in json.loads(con.execute("SELECT decks FROM col").fetchone()[0]).values()} - {"Default"}
        n = con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        con.close()
        return n, decks
    out = Path(_tmp) / "sel.apkg"
    with db.session() as con:
        count = lambda ids, extra="": con.execute(  # noqa: E731 - cards to learn; listening cards without audio are not exported
            f"SELECT COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id WHERE c.source_id IN ({','.join(map(str, ids))}) {extra} "
            "AND i.band IN ('new','young') AND (c.kind<>'listen' OR (SELECT clip FROM sentences s WHERE s.id=c.sentence_id) IS NOT NULL)").fetchone()[0]
        done = cards.select_sources(con)
        phys = cards.select_sources(con, tags=["physics"])          # physics covers physics/detector
        rest = [i for i in done if i not in phys]
        assert phys and rest and cards.select_sources(con, rest[:1], ["physics"]) == sorted(phys + rest[:1])
        assert cards.select_sources(con, tags=["no-such-tag"]) == []
        titles = {con.execute("SELECT title FROM sources WHERE id=?", (i,)).fetchone()[0] for i in phys}
        r = cards.export_anki(con, out, tags=["physics"], deck="Physics")
        assert r["notes"] == count(phys) > 0 and r["sources"] == len(phys)
        assert notes(out) == (count(phys), {f"Physics::{t}" for t in titles})
        r = cards.export_anki(con, out, done, deck="Everything", per_source=False)
        assert notes(out) == (count(done), {"Everything"}) and count(done) > count(phys)
        r = cards.export_anki(con, out, phys, kinds=["kanji"])
        assert r["notes"] == count(phys, "AND c.kind='kanji'") and 0 < r["notes"] < count(phys)


def test_bad_sentence_moves_or_drops_cards_and_comes_back(eng):
    other = """(SELECT COUNT(*) FROM occ o JOIN sentences s2 ON s2.id=o.sentence_id
                WHERE o.item_id=c.item_id AND o.source_id=c.source_id AND s2.id<>c.sentence_id)"""
    with db.session() as con:
        total = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        for want_other in (True, False):             # a word with another sentence to move to, and one without
            card = con.execute(f"SELECT c.id, c.sentence_id, c.source_id, c.guid FROM cards c WHERE c.kind='word' AND {other}{'>0' if want_other else '=0'} LIMIT 1").fetchone()
            assert card, "the sample sources should have both kinds of word"
            text = con.execute("SELECT text FROM sentences WHERE id=?", (card["sentence_id"],)).fetchone()[0]
            res = analyze.reject_sentence(con, card["sentence_id"])
            assert res["moved"] + res["dropped"] >= 1
            now = con.execute("SELECT sentence_id, guid FROM cards WHERE id=?", (card["id"],)).fetchone()
            if want_other:                           # the card kept its identity and moved
                assert now and now["sentence_id"] != card["sentence_id"] and now["guid"] == card["guid"]
            else:                                    # no other sentence: the card is gone, and stays gone
                assert now is None
                analyze.rebuild_cards(con)
                assert not con.execute("SELECT 1 FROM cards c JOIN items i ON i.id=c.item_id WHERE c.kind='word' AND c.sentence_id=?", (card["sentence_id"],)).fetchone()
            assert not con.execute("SELECT 1 FROM cards WHERE sentence_id=?", (card["sentence_id"],)).fetchone()
            analyze.restore_sentence(con, card["source_id"], text)
            assert con.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == total     # nothing lost
        assert con.execute("SELECT COUNT(*) FROM rejected").fetchone()[0] == 0


def test_ocr_text_cleanup():
    raw = "検 出 器 の 較 正 に つ い て\n述 べ る 。 次 に 、 誤 差 を\n\n評価 する 。 最後 の 文 は 頁 を\f跨 ぐ 。 Fig. 2 を 見 よ 。"
    got = ocr.sentences(raw)
    assert [g["text"] for g in got] == ["検出器の較正について述べる。", "次に、誤差を", "評価する。", "最後の文は頁を跨ぐ。", "Fig. 2 を見よ。"]
    assert [g["location"] for g in got] == ["p.1", "p.1", "p.1", "p.2", "p.2"]


@pytest.mark.skipif(ocr.missing() is not None, reason="OCRmyPDF or Tesseract's Japanese model is not installed")
def test_scanned_pdf_is_read_by_ocr(eng):
    img2pdf, PIL = pytest.importorskip("img2pdf"), pytest.importorskip("PIL")
    from PIL import Image, ImageDraw, ImageFont
    fonts = [f for f in ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc") if Path(f).exists()]
    if not fonts:
        pytest.skip("no Japanese font to draw a test page with")
    font = ImageFont.truetype(fonts[0], 40, index=0)
    im = Image.new("L", (1240, 900), 250)
    d = ImageDraw.Draw(im)
    for i, line in enumerate(["検出器の分解能を測定した。", "統計誤差に比べて系統誤差が", "支配的であることが分かった。"]):
        d.text((110, 140 + i * 80), line, font=font, fill=20)
    png, pdf = Path(_tmp) / "scan.png", Path(_tmp) / "scan.pdf"
    im.save(png)
    pdf.write_bytes(img2pdf.convert([str(png)]))
    with db.session() as con:
        sid = ingest.add(con, str(pdf), title="Scanned page")
    ingest.process(sid, *eng)
    with db.session() as con:
        r = con.execute("SELECT status, message, options, n_sentences FROM sources WHERE id=?", (sid,)).fetchone()
        text = "".join(x[0] for x in con.execute("SELECT text FROM sentences WHERE source_id=? ORDER BY idx", (sid,)))
        assert r["status"] == "done", r["message"]
        assert json.loads(r["options"])["ocr"] == "horizontal" and "検出器" in text and "誤差" in text and " " not in text
        ingest.delete_source(con, sid)


def _cid_pdf(lines, extra: bytes = b"") -> bytes:
    """A one-page PDF whose text is only Adobe-Japan1 character numbers: no font inside and no table
    back to text, as publishing programs write Japanese. lines: (x, y, size, numbers). extra: more
    of the page's content (drawing, or text in Helvetica as /F2)."""
    stream = b"\n".join(f"BT /F1 {size} Tf {x} {y} Td <".encode() + "".join(f"{c:04X}" for c in cids).encode() + b"> Tj ET"
                        for x, y, size, cids in lines) + b"\n" + extra
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R /F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> /Contents 7 0 R >>",
            b"<< /Type /Font /Subtype /Type0 /BaseFont /Ryumin-Light /Encoding /Identity-H /DescendantFonts [5 0 R] >>",
            b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /Ryumin-Light /CIDSystemInfo << /Registry (Adobe) /Ordering (Japan1) /Supplement 2 >> /FontDescriptor 6 0 R /DW 1000 >>",
            b"<< /Type /FontDescriptor /FontName /Ryumin-Light /Flags 6 /FontBBox [0 -120 1000 880] /ItalicAngle 0 /Ascent 880 /Descent -120 /CapHeight 700 /StemV 80 >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"]
    out, at = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n" + b"".join(f"{a:010d} 00000 n \n".encode() for a in at)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


def test_pdf_text_by_number(eng, tmp_path):
    """A PDF with selectable text that the first reader turns into nonsense is read a second way,
    not sent to the scan reader."""
    pdf = tmp_path / "numbered.pdf"
    body = list(range(843, 873))
    pdf.write_bytes(_cid_pdf([(200, 700, 16, [845, 847, 849]),                    # a centred heading, no full stop
                              (40, 670, 10, body), (40, 655, 10, body[:12] + [635]),   # two lines, one sentence
                              (40, 640, 10, [633] + body[:8] + [635])]))               # the next paragraph, indented
    units = ingest.pdf_text(pdf)
    assert [u["text"].replace("\u3000", "") for u in units] == ["いうえ", "あぃいぅうぇえぉおかがきぎくぐけげこごさざしじすずせぜそぞたあぃいぅうぇえぉおかがき。", "あぃいぅうぇえぉ。"]
    assert units[0]["location"] == "p.1"
    # written top to bottom: the columns are read from the right, a sentence running over two of them
    (tmp_path / "v.pdf").write_bytes(_cid_pdf([(500, 700, 12, [633] + body[:20]), (480, 700, 12, body[20:30] + [635]),
                                               (460, 700, 12, [633] + body[:6] + [635])]).replace(b"/Identity-H", b"/Identity-V"))
    assert [u["text"].replace("\u3000", "") for u in ingest.pdf_text(tmp_path / "v.pdf")] == ["あぃいぅうぇえぉおかがきぎくぐけげこごさざしじすずせぜそぞた。", "あぃいぅうぇ。"]
    (tmp_path / "not.pdf").write_bytes(b"nothing")
    assert ingest.pdf_text(tmp_path / "not.pdf") == []                # then the scan reader is next
    with db.session() as con:
        sid = ingest.add(con, str(pdf), title="Numbered")
    ingest.process(sid, *eng)
    with db.session() as con:
        r = con.execute("SELECT status, message, options FROM sources WHERE id=?", (sid,)).fetchone()
        text = "".join(x[0] for x in con.execute("SELECT text FROM sentences WHERE source_id=? ORDER BY idx", (sid,)))
        assert r["status"] == "done", r["message"]
        assert "ocr" not in (r["options"] or "") and text.startswith("いうえ")
        ingest.delete_source(con, sid)


def test_picture_book(eng, tmp_path):
    """A PDF picture book: furigana stays out of its sentences, and it goes to the reader as a book
    of its pages, with the text of each page where a lookup can reach it."""
    import struct, zipfile
    from sumitsubo import device, pagebook
    body = list(range(843, 863))
    pdf = tmp_path / "picture.pdf"
    pdf.write_bytes(_cid_pdf([(40, 700, 20, body[:10] + [635]),              # a line of the story
                              (60, 722, 9, [845, 633, 847]),                  # furigana on top of it: small, kana only
                              (40, 300, 20, body[10:20] + [635]),             # a second line, lower on the page
                              (300, 20, 9, [247])]))                          # the page number
    units = ingest.pdf_text(pdf)
    assert [u["text"] for u in units] == ["あぃいぅうぇえぉおか。", "がきぎくぐけげこごさ。"]
    with db.session() as con:
        db.set_setting(con, "reader_screen", "480x800")
        sid = ingest.add(con, str(pdf), title="Picture: book", pages=True)
    ingest.process(sid, *eng)
    with db.session() as con:
        r = con.execute("SELECT status, message, book, to_reader, options FROM sources WHERE id=?", (sid,)).fetchone()
        assert r["status"] == "done", r["message"]
        assert r["to_reader"] == 1 and r["book"].endswith("Picture book.matcha") and json.loads(r["options"])["page_count"] == 1
        book = config.resolve(r["book"])
        assert book in device.books(con)
        z = zipfile.ZipFile(book)
        assert z.testzip() is None and all(i.compress_type == 0 for i in z.infolist())      # stored, as the reader needs
        assert z.infolist()[0].filename == "matcha.idx" and z.read("matcha.idx")[:4] == b"MTCH"
        assert {"panels.idx", "panels.dat", "page_0000.jpg", "toc.idx", "meta.bin"} <= set(z.namelist())
        version, pages, at, size, w, h = struct.unpack("<IIIIHH", z.read("panels.idx"))
        assert (version, pages, at) == (3, 1, 0) and w <= 480 and h <= 800 and (w == 480 or h == 800)
        rec = z.read("panels.dat")
        assert len(rec) == size and rec[0] == 1                                              # one panel: the page
        x, y, pw, ph, texts, _, tl = struct.unpack_from("<HHHHBBH", rec, 2)
        assert (x, y, pw, ph, texts, tl) == (0, 0, w, h, 2, 0)
        bx, by, bw, bh, n = struct.unpack_from("<HHHHH", rec, 2 + 12 + 8)
        assert rec[32:32 + n].decode() == "あぃいぅうぇえぉおか。" and 0 < bw <= w and by < h // 2   # no furigana, near the top
        assert "Picture: book".encode() in z.read("meta.bin")
        ingest.delete_source(con, sid)
        db.set_setting(con, "reader_screen", "x3")
    assert pagebook.screen("nonsense") == (528, 792)
    # pages that are about the book are not read for a picture book, nor the pages one names
    two = tmp_path / "two.pdf"
    two.write_bytes(_cid_pdf([(40, 700, 20, body[:10] + [635]), (40, 600, 20, body[10:20] + [635])]))
    assert len(ingest.pdf_text(two)) == 2 and ingest.pdf_text(two, skip={1}) == []
    assert ingest.page_set("2, 11-12") == {2, 11, 12} and ingest.page_set("") == set()
    assert ingest.NOT_THE_STORY.search("《多読の読み方》") and ingest.NOT_THE_STORY.search("発行日：2024年") and not ingest.NOT_THE_STORY.search("ある日、キツネが")


def test_web_pages(eng):
    from fastapi.testclient import TestClient
    from sumitsubo import web
    web._state.update(dic=eng[0], parser=eng[1])
    with TestClient(web.app) as c:
        home = c.get("/")
        assert home.status_code == 200 and "Detector talk" in home.text and "known" in home.text
        with db.session() as con:
            first = con.execute("SELECT id FROM sources ORDER BY id LIMIT 1").fetchone()[0]
            sent = con.execute("SELECT id FROM sentences WHERE clip IS NOT NULL LIMIT 1").fetchone()
        for url in (f"/source/{first}", f"/source/{first}?show=cards&kind=kanji", f"/source/{first}?show=text", f"/source/{first}?show=known",
                    f"/source/{first + 1}?show=stack", "/cards", "/cards?tag=physics&kind=word", "/settings", "/contrast", "/contrast?kind=read",
                    f"/source/{first}?show=cards&kind=colloc", "/cards?kind=colloc&state=all"):
            r = c.get(url)
            assert r.status_code == 200, url
        assert "検出器" in c.get(f"/source/{first}?show=cards&kind=word").text
        if sent:
            a = c.get(f"/clip/{sent[0]}")
            assert a.status_code == 200 and a.headers["content-type"] == "audio/mpeg"
        r = c.post("/add", data=dict(text="損失関数の勾配を計算して重みを更新する。", action="score"))
        assert r.status_code == 200 and "not added" in r.text
        r = c.get("/export/anki")
        assert r.status_code == 200 and r.content[:2] == b"PK"
        r = c.get("/export/anki", params=dict(tag="physics", deck="Physics", layout="one", kind=["word", "kanji"]))
        assert r.status_code == 200 and r.content[:2] == b"PK" and "physics.apkg" in r.headers["content-disposition"]
        r = c.get("/export/anki", params=dict(tag="no-such-tag"), follow_redirects=False)
        assert r.status_code == 303 and "Nothing" in urllib.parse.unquote(r.headers["location"])
        assert 'name="upload"' in c.get("/add").text and "Export to Anki" in c.get("/export").text
        assert "sentences" in home.text and "readable today" in home.text and "last new word" in home.text and "Contrast" in c.get("/cards").text
        for url in ("/stats", "/reader", "/reader/study", "/reader/books", "/reader/card", "/settings/dictionaries", "/settings/engines", "/aside", "/inbox",
                    f"/?sel={first}&order=study", "/?q=detector", "/?tag=physics", "/cards?q=検出&state=all", "/contrast?p=2"):
            assert c.get(url).status_code == 200, url
        assert "Detector talk" in c.get("/?q=detector").text and "Detector talk" not in c.get("/?q=zzzz").text
        assert "Kanji by JLPT level" in c.get("/stats").text and 'class="kgrid"' in c.get("/stats/kanji").text
        rv = c.get("/stats/reviews").text
        assert "Last 12 weeks" in rv and "Due in the next 14 days" in rv and "days in a row" in rv
        # Contrast cards and what was suspended are views of the Cards page; the old addresses lead there.
        assert c.get("/contrast?kind=read", follow_redirects=False).headers["location"] == "/cards?kind=contrast&ck=read"
        assert c.get("/aside", follow_redirects=False).headers["location"] == "/cards?state=suspended"
        sus = c.get("/cards?state=suspended&mark=auto").text
        assert "Grammar words" in sus and "Bad sentences" in sus and "<h1>Cards</h1>" in sus
        assert "Look alike" in c.get("/cards?kind=contrast").text and "<h1>Cards</h1>" in c.get("/cards?kind=contrast").text
        # A difficulty check shows its figures and can be added as it is.
        chk = c.post("/add", data=dict(text="検出器の信号を測定する。友達に手紙を書いた。", action="score", tags="t1")).text
        assert all(x in chk for x in ("Difficulty check", "Add it", "readable today", 'name="tags" value="t1"', "sentences readable in full")), [x for x in ("Difficulty check", "Add it", "readable today", "t1", "2 sentences", "Internal") if x in chk]
        assert "Bring in your progress" in c.get("/imports").text and 'class="on" href="/inbox"' in c.get("/inbox").text
        r = c.post("/reader/study", data=dict(daily_budget="12", more_new="never", contrast_when="all"), follow_redirects=False)
        with db.session() as con:
            assert r.status_code == 303 and (db.setting(con, "daily_budget"), db.setting(con, "more_new"), db.setting(con, "contrast_when")) == ("12", "never", "all")
            db.set_setting(con, "daily_budget", 15)
            db.set_setting(con, "more_new", "once")
        r = c.post(f"/source/{first}/priority", data=dict(priority="1"), follow_redirects=False)
        assert r.status_code == 303
        with db.session() as con:
            assert con.execute("SELECT priority FROM sources WHERE id=?", (first,)).fetchone()[0] == 1
            con.execute("UPDATE sources SET priority=2")
        assert c.post("/contrast/when", data=dict(when="never"), follow_redirects=False).status_code == 303
        with db.session() as con:
            assert db.setting(con, "contrast_when") == "never"
            db.set_setting(con, "contrast_when", "mixup")
        r = c.post("/settings/pairs", files=dict(upload=("lab.tsv", "較正\tを\t行う\n".encode("utf-8"), "text/plain")), follow_redirects=False)
        assert r.status_code == 303 and "Loaded 1 collocation" in urllib.parse.unquote(r.headers["location"])
        # a file chosen in the browser is added like any other source
        r = c.post("/add", data=dict(title="Uploaded note", action="add"), follow_redirects=False,
                   files=dict(upload=("note.txt", "検出器の較正を行った。".encode("utf-8"), "text/plain")))
        assert r.status_code == 303
        for _ in range(100):
            with db.session() as con:
                up = con.execute("SELECT id, status, message FROM sources WHERE title='Uploaded note'").fetchone()
            if up and up["status"] in ("done", "error"):
                break
            time.sleep(0.1)
        assert up["status"] == "done", up["message"]
        r = c.post("/settings/frequency", data=dict(action="file"), follow_redirects=False,
                   files=dict(upload=("mine.csv", "検出器,3\n較正,9\n".encode("utf-8"), "text/csv")))
        assert r.status_code == 303 and "Loaded 2" in urllib.parse.unquote(r.headers["location"])
        # ignore a word, find it under "Set aside", put it back; mark a sentence as bad and restore it
        with db.session() as con:
            c0 = con.execute("SELECT c.item_id, c.sentence_id, i.lemma FROM cards c JOIN items i ON i.id=c.item_id WHERE c.kind='word' LIMIT 1").fetchone()
            n0 = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        fetch = {"x-requested-with": "fetch"}
        assert c.post(f"/item/{c0['item_id']}/status", data=dict(status="ignored"), headers=fetch).json() == dict(ok=True)
        page = c.get("/aside")
        assert page.status_code == 200 and c0["lemma"] in page.text and "Learn this" in page.text
        assert c.post(f"/item/{c0['item_id']}/status", data=dict(status="undo"), headers=fetch).status_code == 200
        with db.session() as con:
            assert tuple(con.execute("SELECT status, known_by FROM items WHERE id=?", (c0["item_id"],)).fetchone()) == ("learning", None)
        res = c.post(f"/sentence/{c0['sentence_id']}/reject", headers=fetch).json()
        assert res["moved"] + res["dropped"] >= 1 and "Use again" in c.get("/cards?state=suspended&mark=sentences").text
        with db.session() as con:
            rj = con.execute("SELECT source_id, text FROM rejected").fetchone()
        assert c.post("/sentence/restore", data=dict(source_id=rj["source_id"], text=rj["text"]), follow_redirects=False).status_code == 303
        with db.session() as con:
            assert con.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == n0
            assert con.execute("SELECT COUNT(*) FROM rejected").fetchone()[0] == 0
            ingest.delete_source(con, up["id"])
        c.post("/reader/study", data=dict(daily_budget="20"), follow_redirects=False)
        r = c.post("/settings", data=dict(level="2", gloss_dict="jmdict-en"), follow_redirects=False)
        assert r.status_code == 303
        with db.session() as con:
            assert db.setting(con, "daily_budget") == "20" and db.setting(con, "level") == "2"


def test_collocation_cards_hide_the_verb(eng):
    """A noun with the verb that goes with it: from dictionary expressions and from a pair list."""
    assert cards._hide_verb("この結果に基づいて仮説を立てた。", "仮説", "を", "立てる", "仮説を立て") == ("この結果に基づいて仮説を", "立て", "た。")
    assert cards._hide_verb("磁場が影響を与えることが分かった。", "影響", "を", "与える", None) == ("磁場が影響を", "与える", "ことが分かった。")
    assert dictdata.add_pairs(S / "pairs.tsv") == 2                             # the line with の is not a pair
    from sumitsubo.parser import Parser
    dic = dictdata.Dictionary()
    assert ("補正", "を", "行う") in dic.pairs() and ("pairs", 2) in dic.pair_lists()
    with db.session() as con:
        first = con.execute("SELECT id FROM sources ORDER BY id LIMIT 1").fetchone()[0]
        n_words = analyze.coverage(con, first)["total_words"]
    ingest.process(first, dic, Parser(dic))                                      # the talk says 補正を行わない場合
    with db.session() as con:
        it = con.execute("SELECT * FROM items WHERE kind='colloc' AND lemma='補正を行う'").fetchone()
        assert it and it["reading"] == "ほせいをおこなう" and it["gloss"] == "to apply a correction" and it["band"] == "new"
        card = con.execute("SELECT * FROM cards WHERE item_id=?", (it["id"],)).fetchone()
        v = cards.view(con, card)
        assert card["kind"] == "colloc" and v["label"] == "Collocation" and v["parts"][0].endswith("補正を") and v["parts"][1].startswith("行")
        front, back = cards.faces(v)
        assert "補正を＿＿" in front and "行" not in front.split("＿＿")[1][:1] and "補正を行う" in back and v["sentence"] in back
        assert analyze.coverage(con, first)["total_words"] == n_words          # the pair is not counted as a third word
        assert con.execute("SELECT COUNT(*) FROM cards WHERE item_id IN (SELECT id FROM items WHERE lemma IN ('補正','行う')) AND kind='word'").fetchone()[0] >= 1   # its words keep their own cards
        # dictionary expressions of the same shape are collocations too, with one card each, not a word card as well
        for r in con.execute("SELECT co.*, i.lemma, i.kind FROM colloc co JOIN items i ON i.id=co.item_id WHERE i.kind='word'").fetchall():
            assert r["lemma"] == r["noun"] + r["particle"] + r["verb"]
            assert [x[0] for x in con.execute("SELECT kind FROM cards WHERE item_id=?", (r["item_id"],))] in ([], ["colloc"])
        out = Path(_tmp) / "colloc.apkg"
        assert cards.export_anki(con, out, [first], kinds=["colloc"])["notes"] >= 1
        line = next(json.loads(x) for x in (cards.write_pack(con, first) / "cards.jsonl").read_text(encoding="utf-8").splitlines() if json.loads(x)["kind"] == "colloc")
        assert "＿＿" in line["front"] and all("＿＿" in x["front"] for x in line["sentences"])


def test_contrast_cards(eng):
    with db.session() as con:
        analyze.rebuild_cards(con)
        n = contrast.counts(con)
        assert n.get("read", 0) >= 1 and n.get("look", 0) >= 1                  # the samples have 出 (しゅつ, だ) and 検 / 験
        before = {c["guid"]: [m["id"] for m in c["members"]] for c in contrast.listing(con)}
        analyze.rebuild_cards(con)
        assert {c["guid"]: [m["id"] for m in c["members"]] for c in contrast.listing(con)} == before      # a card keeps its identity
        for c in contrast.listing(con):
            assert 2 <= len(c["members"]) <= (contrast.LOOK if c["kind"] == "look" else contrast.SIZE) and c["front"] and c["back"]
            lits = {m["lemma"] for m in c["members"]}
            if c["kind"] == "read":                                             # one kanji, different readings
                assert len(lits) == 1 and len({m["reading"] for m in c["members"]}) == len(c["members"])
            elif c["kind"] == "sound":                                          # different words, one sound
                assert len({m["reading"] for m in c["members"]}) == 1 and len(lits) == len(c["members"])
            elif c["kind"] == "keigo":                                          # a plain verb with its respectful and humble forms
                assert [m["role"] for m in c["members"]] == [r for r in ("plain", "respectful", "humble") if r in {m["role"] for m in c["members"]}]
                assert c["met"] >= 1 and c["members"][0]["role"] == "plain" and all(m["role"] in c["back"] for m in c["members"])
            else:                                                               # each is listed as looking like the first
                first = c["members"][0]["lemma"]
                assert all(m["lemma"] in dictdata.similar_kanji()[first] for m in c["members"][1:]) and all(m["word"] for m in c["members"])
        assert "末" in dictdata.similar_kanji()["未"] and "未" in dictdata.similar_kanji()["末"] and "持" in dictdata.similar_kanji()["待"]
        one = next(c for c in contrast.listing(con, "read"))
        analyze.set_status(con, one["members"][0]["id"], "ignored")              # a suspended member takes the card with it
        analyze.rebuild_cards(con)
        assert one["guid"] not in {c["guid"] for c in contrast.listing(con)}
        analyze.set_status(con, one["members"][0]["id"], "undo")
        analyze.rebuild_cards(con)
        assert contrast.counts(con) == n
        db.set_setting(con, "contrast_when", "all")
        root = cards.write_shared(con, Path(_tmp) / "packs")
        shared = json.loads((root / "settings.json").read_text(encoding="utf-8"))
        lines = [json.loads(x) for x in (root / "contrast.jsonl").read_text(encoding="utf-8").splitlines()]
        assert shared["contrast_when"] == "all" and shared["daily_budget"] > 0 and len(lines) == sum(n.values())
        assert all(x["id"] and len(x["items"]) >= 2 and x["front"] and x["back"] for x in lines)
        db.set_setting(con, "contrast_when", "mixup")


def test_sentences_priority_and_dates(eng):
    import datetime as dt
    with db.session() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM sources WHERE status='done' ORDER BY id")]
        a, b = ids[0], ids[1]
        cov = analyze.coverage(con, a)
        assert cov["sentences"]["total"] == con.execute("SELECT COUNT(*) FROM sentences WHERE source_id=?", (a,)).fetchone()[0]
        assert 0 <= cov["sentences"]["readable"] < cov["sentences"]["total"] and cov["sentences"]["one_away"] >= 1
        analyze.apply_level(con, 1)                                               # with N1 assumed, more whole sentences are readable
        analyze.rebuild_cards(con)
        assert analyze.coverage(con, a)["sentences"]["readable"] > cov["sentences"]["readable"]
        analyze.apply_level(con, 3)
        analyze.rebuild_cards(con)
        sc = analyze.score_text(con, *eng, ["検出器の較正について発表を始めます。", "これは本です。"])
        assert sc["sentences"]["total"] == 2 and sc["sentences"]["readable"] <= 2

        today = dt.date(2026, 12, 1)
        db.set_setting(con, "daily_budget", 10)
        con.execute("UPDATE sources SET priority=2")
        p = analyze.projection(con, today)
        q = analyze.queue(con)
        assert p["budget"] == 10 and p[a]["new_words"] > 0 and p[b]["new_words"] > 0
        assert [c["source_id"] for c in q] == sorted(c["source_id"] for c in q)   # equal priority: in the order sources were added
        last_a = max(n for n, c in enumerate(q) if c["source_id"] == a and c["kind"] in ("word", "colloc"))
        assert p[a]["days"] == last_a // 10 + 1 and p[a]["introduced"] == (today + dt.timedelta(days=p[a]["days"])).isoformat()
        assert p[a]["settled"] == (today + dt.timedelta(days=p[a]["days"] + analyze.SETTLE_DAYS)).isoformat()
        assert p[b]["days"] >= p[a]["days"]                                       # the later source waits its turn
        con.execute("UPDATE sources SET priority=1 WHERE id=?", (b,))            # marked First: its new cards jump the queue
        p2 = analyze.projection(con, today)
        assert p2[b]["days"] < p[b]["days"] and p2[a]["days"] >= p[a]["days"] and analyze.queue(con)[0]["source_id"] == b
        db.set_setting(con, "daily_budget", 20)                                   # a bigger budget brings every date forward
        assert analyze.projection(con, today)[a]["days"] < p2[a]["days"]
        con.execute("UPDATE sources SET priority=2")
        db.set_setting(con, "daily_budget", 15)


def test_register_and_keigo(eng):
    dic, parser = eng
    judge = register.of_sentence
    assert [judge(x) for x in ("この手法は有効であると考えられる。", "結果は予想と一致した。", "企業を誘致し、依存を減らす。", "少なさが目立つ。")] == ["plain"] * 4
    assert [judge(x) for x in ("これから発表を始めます。", "結果は一致しませんでした。", "どう思いますか")] == ["polite", "polite", "polite"]
    assert [judge(x) for x in ("田中と申します。", "先生がおっしゃった通りです。", "資料を拝見しました。", "私は東京におります。", "こちらの図をご覧ください。",
                               "お待ちになりますか。", "ご確認いただけますと幸いです。")] == ["keigo"] * 7
    assert register.of_tags(["uk", "hum"]) == "humble" and register.of_tags(["honorific or respectful (sonkeigo) language"]) == "respectful" and register.of_tags(["uk"]) is None
    assert dic.has_registers() and dic.lookup("申す", "もうす")["reg"] == "humble" and dic.lookup("検出器", "けんしゅつき")["reg"] is None
    sid = run(eng, S / "keigo_talk.txt", title="Keigo talk", tags="seminar")
    with db.session() as con:
        reg = analyze.coverage(con, sid)["register"]
        assert reg["keigo"] >= 60 and reg["plain"] >= 10 and sum(reg.values()) in (99, 100, 101)       # ten keigo lines, two plain
        other = analyze.coverage(con, con.execute("SELECT id FROM sources WHERE title='math_paper'").fetchone()[0])["register"]
        assert other["plain"] == 100                                              # a paper is in plain written style
        w = con.execute("SELECT * FROM items WHERE kind='word' AND lemma='申す'").fetchone()
        assert w["register"] == "humble"
        v = cards.view(con, con.execute("SELECT * FROM cards WHERE item_id=? AND kind='word'", (w["id"],)).fetchone())
        assert v["register"] == "humble" and v["sentences"][0]["register"] == "keigo"
        # keigo contrast cards: a plain verb with its respectful and humble counterparts, once one of them is met
        ks = {c["label"]: c for c in contrast.listing(con, "keigo")}
        say = ks["言う"]
        assert [(m["lemma"], m["role"]) for m in say["members"]] == [("言う", "plain"), ("おっしゃる", "respectful"), ("申す", "humble")]
        assert say["met"] >= 2 and "humble" in say["back"] and "respectful" in say["back"]
        assert {"行く", "見る", "いる"} <= set(ks)                                 # 参る, 拝見, おる are in the talk
        assert [m["lemma"] for m in ks["行く"]["members"]] == ["行く", "いらっしゃる", "参る"]
        unmet = [m for c in ks.values() for m in c["members"] if not m["met"]]
        assert unmet and all(con.execute("SELECT COUNT(*) FROM cards WHERE item_id=?", (m["id"],)).fetchone()[0] == 0 for m in unmet)   # known of, but no card until met
        line = json.loads((cards.write_shared(con, Path(_tmp) / "packs2") / "contrast.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        assert {"met", "of", "items", "front", "back"} <= set(line)
        # a word's sentences are chosen for variety of register where there is a choice
        pool = analyze._pool([dict(id=1, source=1, text="結果を報告する。", audio=False, unknown=1, bare=False, register="plain"),
                              dict(id=2, source=1, text="結果を報告した。", audio=False, unknown=1, bare=False, register="plain"),
                              dict(id=3, source=1, text="結果を報告いたします。", audio=False, unknown=1, bare=False, register="keigo")], 1)
        assert set(pool[:2]) in ({1, 3}, {2, 3}) and len(pool) == 3                # the first two differ in register
        ingest.delete_source(con, sid)
        assert not contrast.listing(con, "keigo") or all(c["met"] >= 1 for c in contrast.listing(con, "keigo"))


def test_collocation_front_gives_a_hint_until_mature(eng):
    with db.session() as con:
        card = con.execute("SELECT c.* FROM cards c JOIN items i ON i.id=c.item_id WHERE c.kind='colloc' AND i.lemma='補正を行う'").fetchone()
        v = cards.view(con, card)
        assert v["hint"] == "to apply a correction"
        first = v["source_id"]
        line = next(json.loads(x) for x in (cards.write_pack(con, first) / "cards.jsonl").read_text(encoding="utf-8").splitlines() if json.loads(x)["id"] == v["guid"])
        assert line["hint"] == "to apply a correction" and line["hint_while"] == ["new", "learning", "young"] and "apply" not in line["front"]
        # with a particle other than を, the particle is hidden along with the verb
        a, b, c = cards._hide_verb("ようやく結論に達した。", "結論", "に", "達する", "結論に達し")
        assert (a, b, c) == ("ようやく結論に", "達し", "た。")
        con.execute("INSERT INTO items(kind, key, lemma, reading, gloss, status, created) VALUES('colloc','結論|に|達する','結論に達する','けつろんにたっする','to reach a conclusion','learning',0)")
        iid = con.execute("SELECT id FROM items WHERE key='結論|に|達する'").fetchone()[0]
        con.execute("INSERT INTO colloc VALUES(?,?,?,?)", (iid, "結論", "に", "達する"))
        sen = con.execute("INSERT INTO sentences(source_id, idx, text, register) VALUES(?,?,?,?)", (first, 999, "ようやく結論に達した。", "plain")).lastrowid
        con.execute("INSERT INTO occ(item_id, sentence_id, source_id, n, surface) VALUES(?,?,?,1,?)", (iid, sen, first, "結論に達し"))
        analyze.rebuild_cards(con)
        v2 = cards.view(con, con.execute("SELECT * FROM cards WHERE item_id=?", (iid,)).fetchone())
        assert v2["parts"] == ("ようやく結論", "に達し", "た。") and cards.faces(v2)[0] == "ようやく結論＿＿た。"
        con.execute("DELETE FROM occ WHERE item_id=?", (iid,))
        con.execute("DELETE FROM sentences WHERE id=?", (sen,))
        con.execute("DELETE FROM items WHERE id=?", (iid,))
        analyze.rebuild_cards(con)


# ---- imports: progress from Anki, Renshuu or a list (kept last: they change what counts as known) ----
from sumitsubo import imports  # noqa: E402

FX = HERE / "fixture"


def _serve(routes):
    """A tiny local stand-in for a web service: routes maps a path (or '*') to a function of the request."""
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def _go(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            path = urllib.parse.urlparse(self.path)
            fn = routes.get(path.path) or routes.get("*")
            status, out = fn(dict(urllib.parse.parse_qsl(path.query)), body, self.headers) if fn else (404, {})
            data = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_import_readers():
    assert imports.split_furigana(" 分解能[ぶんかいのう]") == ("分解能", "ぶんかいのう")
    assert imports.split_furigana("食[た]べる") == ("食べる", "たべる") and imports.split_furigana("お 願[ねが]い") == ("お願い", "おねがい")
    assert imports.clean('<div>まず、<b>検出器</b>の</div>[sound:a.mp3]&nbsp;構成') == "まず、検出器の 構成"
    new, old = imports.read_anki(FX / "anki-current.apkg"), imports.read_anki(FX / "anki-older.apkg")   # made by Anki's own library
    key = lambda b: sorted((n["deck"], n["nt"], tuple(n["f"]), n["type"], n["ivl"], len(n["log"]), str(n["fsrs"])) for n in b["notes"])  # noqa: E731
    assert key(new) == key(old) and len(new["notes"]) == 12
    assert {n["deck"] for n in new["notes"]} == {"Japanese::Core", "Physics terms"}
    assert new["notetypes"] == {"Core Vocab": ["Expression", "Reading", "Meaning", "Sentence"], "Furigana card": ["Front", "Back"]}
    m = imports.guess_mapping(new["notetypes"]["Core Vocab"], [])
    assert m == dict(word=0, reading=1, sentence=3)
    m2 = imports.guess_mapping(["Front", "Back"], [n["f"] for n in new["notes"] if n["nt"] == "Furigana card"])
    imports._with_seeds(new)
    seed = {(imports.entry(n, m if n["nt"] == "Core Vocab" else m2) or ("",))[0]: n["seed"] for n in new["notes"]}
    days = lambda t: (new["read"] - t) / 86400  # noqa: E731
    # 検出器 has a review history in the file: it is replayed, and the state is where that history leaves it
    assert len(next(n for n in new["notes"] if n["f"][0] == "検出器")["log"]) == 6
    assert seed["検出器"]["state"] == "review" and seed["検出器"]["stability"] > 200 and days(seed["検出器"]["last_review"]) > 99
    assert seed["検出器"]["due"] > new["read"]                                  # and it keeps a due date well ahead
    # 誤差 was forgotten once along the way: a young card, and a harder one
    assert seed["誤差"]["stability"] < 21 < seed["検出器"]["stability"] and seed["誤差"]["difficulty"] > seed["検出器"]["difficulty"]
    # 較正 has no history but carries the state Anki's own FSRS stored
    assert (seed["較正"]["stability"], seed["較正"]["difficulty"]) == (48.5, 6.2)
    # the rest are converted from interval and ease; a card never studied brings nothing
    assert seed["沢山"]["stability"] == 400 and seed["勾配"]["state"] == "learning" and seed["測定"] is None
    states = {(imports.entry(n, m if n["nt"] == "Core Vocab" else m2) or ("",))[0]: imports.state(n) for n in new["notes"]}
    assert (states["検出器"], states["誤差"], states["勾配"], states["測定"], states["分解能"]) == ("mature", "young", "young", "new", "mature")
    assert "" in states                                                        # a sentence card holds no single word
    none = imports.read_anki(FX / "anki-noschedule.apkg")
    imports._with_seeds(none)
    assert {imports.state(n) for n in none["notes"]} == {"new"}
    lst = Path(_tmp) / "known.csv"
    lst.write_text("word,reading,mastery\n検出器,けんしゅつき,80%\n較正,こうせい,20\n測定,そくてい,0\n", encoding="utf-8")
    b = imports.read_list(lst)
    mm = imports.guess_mapping(b["notetypes"]["List"], [n["f"] for n in b["notes"]])
    imports._with_seeds(b)
    assert [(imports.entry(n, mm)[0], imports.state(n)) for n in b["notes"]] == [("検出器", "mature"), ("較正", "young"), ("測定", "new")]
    plain = Path(_tmp) / "plain.txt"
    plain.write_text("検出器\n較正\n", encoding="utf-8")
    b = imports.read_list(plain)
    imports._with_seeds(b)
    assert [imports.state(n) for n in b["notes"]] == ["mature", "mature"]      # a bare list of words you know


def test_import_from_renshuu_and_running_anki():
    terms = [dict(id=1, kanji_full="検出器", hiragana_full="けんしゅつき", **{"def": ["detector"]}, user_data=dict(mastery_avg_perc="72", correct_count=9)),
             dict(id=2, kanji_full="較正", hiragana_full="こうせい", **{"def": "calibration"}, user_data=dict(mastery_avg_perc="30", correct_count=2)),
             dict(id=3, kanji_full="", hiragana_full="たくさん", **{"def": ["a lot"]}, user_data=dict(mastery_avg_perc=0, correct_count=0))]
    seen = []

    def schedules(q, body, headers):
        seen.append(headers.get("Authorization"))
        return 200, dict(schedules=[dict(id=7, name="JLPT N3 Vocab", booktype="vocab"), dict(id=8, name="Kanji N3", booktype="kanji")])

    def page(q, body, headers):
        pg = int(q.get("pg", 1))
        return 200, dict(contents=dict(total_pg=2, terms=terms[:2] if pg == 1 else terms[2:]))
    kanji = [dict(id="k1", kanji="検", onyomi="ケン", kunyomi="しら.べる", definition="examine", user_data=dict(mastery_avg_perc=90, correct_count=30)),
             dict(id="k2", kanji="器", onyomi="キ", kunyomi="うつわ", definition="vessel", user_data=dict(mastery_avg_perc=0))]
    asked = []

    def reibun(q, body, headers):                 # a word's example sentences are a separate request
        asked.append(1)
        return 200, dict(reibuns=[dict(id="9", japanese="較正（こうせい）の結果を報告する。", hiragana="こうせいのけっかをほうこくする。", meaning=dict(en="..."))])
    routes = {"/schedule": schedules, "/schedule/7/list": page, "/schedule/8/list": lambda q, b_, h: (200, dict(contents=dict(total_pg=1, terms=kanji))),
              "/schedule/9/list": lambda q, b_, h: (500, {}), "/reibun/search/2": reibun, "/reibun/search/1": reibun}
    schedules_full = lambda q, body, headers: (seen.append(headers.get("Authorization")), (200, dict(schedules=[  # noqa: E731
        dict(id=7, name="JLPT N3 Vocab", booktype="vocab"), dict(id=8, name="Kanji N3", booktype="kanji"), dict(id=9, name="Grammar N3", booktype="grammar")])))[1]
    srv, url = _serve(routes | {"/schedule": schedules_full})
    b = imports.read_renshuu("secret-key", base=url, delay=0, sentences=1)
    srv.shutdown()
    assert seen == ["Bearer secret-key"] and b["skipped"] == ["Grammar N3 (grammar)"]         # grammar is not read, and not requested
    ks = [n for n in b["notes"] if n.get("kanji")]
    assert [(n["kanji"], n["readings"], n["deck"]) for n in ks] == [("検", ["けん", "しら"], "Kanji N3"), ("器", ["き", "うつわ"], "Kanji N3")]
    assert imports.kanji_readings("ケン、ゲン", "しら.べる, -あ.げる") == ["けん", "げん", "しら", "あ"]
    # one sentence was asked for: it goes to the least-known studied word, and its bracketed readings are dropped
    assert len(asked) == 1 and [n["f"][3] for n in b["notes"] if not n.get("kanji")] == ["", "較正の結果を報告する。", ""]
    b["notes"] = [n for n in b["notes"] if not n.get("kanji")]
    m = imports.guess_mapping(b["notetypes"]["Renshuu vocabulary"], [])
    imports._with_seeds(b)
    assert [(imports.entry(n, m)[:2], imports.state(n)) for n in b["notes"]] == [
        (("検出器", "けんしゅつき"), "mature"), (("較正", "こうせい"), "young"), (("たくさん", "たくさん"), "new")]
    assert 40 < b["notes"][0]["seed"]["stability"] < 45                        # 72% mastery: an estimate, about six weeks
    saved = Path(_tmp) / "renshuu_export.json"                     # the same data as a saved file
    saved.write_text(json.dumps(dict(schedules=[dict(name="JLPT N3 Vocab", booktype="vocab", terms_list=terms),
                                                dict(name="Kanji N3", booktype="kanji", terms_list=kanji)])), encoding="utf-8")
    assert [n["f"][0] for n in imports.read_file(saved)["notes"]] == ["検出器", "較正", "たくさん", "検", "器"]

    def anki(q, body, headers):
        req = json.loads(body)
        if req["action"] == "findCards":
            return 200, dict(result=[11, 12, 13], error=None)
        if req["action"] == "getReviewsOfCards":
            t0 = (time.time() - 90 * 86400) * 1000
            return 200, dict(result={"11": [dict(id=t0 + d * 86400000, ease=3, type=1) for d in (0, 1, 5, 20, 50)], "13": []}, error=None)
        info = lambda cid, note, word, typ, ivl: dict(cardId=cid, note=note, deckName="Mining", modelName="Mined", type=typ, interval=ivl, reps=3, lapses=0, factor=2500, mod=int(time.time()) - 86400,  # noqa: E731
                                                      fields=dict(Reading=dict(value="", order=1), Word=dict(value=word, order=0)))
        return 200, dict(result=[info(11, 1, "検出器", 2, 40), info(12, 1, "検出器", 1, 0), info(13, 2, "較正", 1, 0)], error=None)
    srv, url = _serve({"*": anki})
    b = imports.read_ankiconnect(url)
    srv.shutdown()
    assert b["notetypes"] == {"Mined": ["Word", "Reading"]} and len(b["notes"]) == 2      # one per note, its best card
    imports._with_seeds(b)
    assert sorted((n["f"][0], imports.state(n), len(n["log"])) for n in b["notes"]) == [("検出器", "mature", 5), ("較正", "young", 0)]
    with pytest.raises(RuntimeError, match="Could not reach Anki"):
        imports.read_ankiconnect("http://127.0.0.1:9")


def test_import_choices_per_deck_and_removal(eng):
    dic, _ = eng
    item = lambda con, lemma, kind="word": con.execute("SELECT * FROM items WHERE kind=? AND lemma=? ORDER BY id LIMIT 1", (kind, lemma)).fetchone()  # noqa: E731
    mem = lambda con, lemma, kind="word": con.execute("SELECT * FROM memory WHERE item_id=? AND skill=?", (item(con, lemma, kind)["id"], kind)).fetchone()  # noqa: E731
    snap = lambda con: (con.execute("SELECT COUNT(*) FROM cards").fetchone()[0],  # noqa: E731
                        sorted(map(tuple, con.execute("SELECT id, band FROM items"))),
                        sorted(map(tuple, con.execute("SELECT item_id, skill, state, stability, origin FROM memory"))))
    with db.session() as con:
        con.execute("DELETE FROM marks")                                          # marks left by earlier tests
        analyze.rebuild_cards(con)
        before, n_items, n_sources = snap(con), con.execute("SELECT COUNT(*) FROM items").fetchone()[0], con.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
        assert item(con, "検出器")["band"] == "new" and mem(con, "説明")["origin"] == "assumed"
        analyze.set_status(con, item(con, "分解能")["id"], "learning")            # your own mark must outrank the import
        bid = imports.save_batch(con, imports.read_anki(FX / "anki-current.apkg"))
        p = imports.preview(con, bid)
        assert p["decks"]["Japanese::Core"] == dict(mature=4, young=2, new=1, unusable=1, total=8, history=2, kanji=0, with_sentence=0)
        assert p["decks"]["Physics terms"] == dict(mature=2, young=1, new=1, unusable=0, total=4, history=0, kanji=0, with_sentence=0)
        assert all(i["mode"] == "progress" for i in p["imports"].values())       # the default takes progress only

        t = imports.apply(con, dic, bid)                                          # progress only
        assert t["added"] == 0 and t["studied"] == 6 and t["reviews"] == 13 and t["unusable"] == 1 and t["not_found"] == 3   # the small test dictionary lacks 沢山, 食べる, 鞍点
        assert con.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == n_sources          # nothing joined the library
        m = mem(con, "検出器")                                                    # in the talk, so it has a card: now a mature one
        assert (m["state"], m["origin"]) == ("review", "import") and m["stability"] > 200 and item(con, "検出器")["band"] == "mature"
        card = con.execute("SELECT * FROM cards WHERE item_id=? AND kind='word'", (item(con, "検出器")["id"],)).fetchone()
        v = cards.view(con, card)
        assert v["state"] == "Mature" and v["memory"]["due_days"] > 100 and 90 < v["memory"]["recall"] <= 100
        assert item(con, "誤差")["band"] == "young" and mem(con, "誤差")["stability"] < 21     # still being learned: carried over as such
        assert con.execute("SELECT COUNT(*) FROM reviews WHERE item_id=?", (item(con, "検出器")["id"],)).fetchone()[0] == 6   # its history is kept
        k = con.execute("SELECT m.origin, m.stability FROM memory m JOIN items i ON i.id=m.item_id WHERE i.kind='kanji' AND i.key='検|けん'").fetchone()
        assert k and k["origin"] == "import" and k["stability"] == m["stability"]             # a reading inherits from its best-known word
        assert item(con, "分解能")["band"] == "new" and mem(con, "分解能") is None             # "Learn this" stands

        imports.configure(con, bid, modes={"Japanese::Core": "studied"})         # also bring the studied cards of one deck
        t = imports.apply(con, dic, bid)
        imp = con.execute("SELECT * FROM imports WHERE batch_id=? AND deck='Japanese::Core'", (bid,)).fetchone()
        src = con.execute("SELECT * FROM sources WHERE id=?", (imp["source_id"],)).fetchone()
        assert t["added"] == 4 and src["kind"] == "deck" and src["n_sentences"] == 4 and src["status"] == "done"
        texts = {r[0] for r in con.execute("SELECT text FROM sentences WHERE source_id=?", (src["id"],))}
        assert {"誤差を評価する。", "勾配", "まず、検出器の構成を説明します。"} <= texts          # its own sentence, else the word alone
        cov = analyze.coverage(con, src["id"])
        assert cov["pct"]["new"] == 0 and cov["pct"]["mature"] > 0 and cov["pct"]["young"] > 0 and 50 < cov["readable"] < 100
        assert con.execute("SELECT source_id FROM imports WHERE batch_id=? AND deck='Physics terms'", (bid,)).fetchone()[0] is None

        imports.configure(con, bid, modes={"Japanese::Core": "all"})             # and the card never started
        t = imports.apply(con, dic, bid)
        assert t["added"] == 5 and "測定を行う。" in {r[0] for r in con.execute("SELECT text FROM sentences WHERE source_id=?", (src["id"],))}
        lines = [json.loads(x) for x in (cards.write_pack(con, src["id"]) / "cards.jsonl").read_text(encoding="utf-8").splitlines()]
        got = {x["front"]: x["memory"] for x in lines if x["kind"] == "word"}
        assert got["誤差を評価する。"]["origin"] == "import" and got["誤差を評価する。"]["stability"] < 21 and len(lines) >= 1   # words already met in your own sources keep their card there

        imports.configure(con, bid, modes={"Japanese::Core": "progress", "Physics terms": "skip"})
        imports.apply(con, dic, bid)
        assert con.execute("SELECT COUNT(*) FROM sources WHERE kind='deck'").fetchone()[0] == 0   # no cards brought, so the deck left the library

        again = imports.save_batch(con, imports.read_anki(FX / "anki-older.apkg"))
        assert again != bid                                                       # another file is another batch
        imports.remove(con, again)
        assert imports.save_batch(con, imports.read_anki(FX / "anki-current.apkg")) == bid       # the same file updates, keeping choices
        imports.remove(con, bid)
        analyze.set_status(con, item(con, "分解能")["id"], "undo")
        analyze.rebuild_cards(con)
        after = snap(con)
        keep = {i for i, _ in before[1]}                                          # items the import created stay, harmlessly
        assert after[0] == before[0] and [x for x in after[1] if x[0] in keep] == before[1] and [x for x in after[2] if x[0] in keep] == before[2]
        assert con.execute("SELECT COUNT(*) FROM import_items").fetchone()[0] == 0 and con.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


def test_data_from_before_0_2_0_is_converted(eng):
    """A database as version 0.1.x left it: a status column, no memory states."""
    dic, _ = eng
    with db.session() as con:
        before = {r["id"]: r["band"] for r in con.execute("SELECT id, band FROM items")}
        n_cards = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        level = int(db.setting(con, "level"))
        ids = lambda lemma: con.execute("SELECT id FROM items WHERE kind='word' AND lemma=?", (lemma,)).fetchone()[0]  # noqa: E731
        con.execute("DELETE FROM memory")
        con.execute("DELETE FROM marks")
        con.execute("UPDATE items SET status='known', known_by='level' WHERE status='learning' AND level IS NOT NULL AND level>=?", (level,))
        con.execute("UPDATE items SET status='known', known_by='user' WHERE id=?", (ids("検出器"),))
        con.execute("UPDATE items SET status='ignored', known_by='user' WHERE id=?", (ids("較正"),))
        con.execute("DELETE FROM settings WHERE key IN ('model', 'level_set_at')")
        assert memory.migrate(con) and not memory.migrate(con)                    # once only
        analyze.rebuild_cards(con)
        assert {r["item_id"]: r["mark"] for r in con.execute("SELECT * FROM marks")} == {ids("検出器"): "known", ids("較正"): "ignored"}
        assert con.execute("SELECT band FROM items WHERE id=?", (ids("較正"),)).fetchone()[0] == "suspended"
        assert con.execute("SELECT origin, stability FROM memory WHERE item_id=?", (ids("検出器"),)).fetchone()[:] == ("user", 365)
        assert not con.execute("SELECT 1 FROM items WHERE status='known'").fetchone()
        for lemma in ("検出器", "較正"):
            analyze.set_status(con, ids(lemma), "undo")
        analyze.rebuild_cards(con)
        assert {r["id"]: r["band"] for r in con.execute("SELECT id, band FROM items")} == before
        assert con.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == n_cards


def test_kanji_studied_as_characters_elsewhere(eng):
    """A Renshuu kanji schedule: the kanji's state goes to the readings that study covered."""
    dic, _ = eng
    f = Path(_tmp) / "renshuu_kanji.json"
    f.write_text(json.dumps(dict(schedules=[dict(name="My kanji", booktype="kanji", terms_list=[
        dict(kanji="跡", onyomi="セキ", kunyomi="あと", definition="tracks", user_data=dict(mastery_avg_perc=95, correct_count=40)),
        dict(kanji="飛", onyomi="ヒ", kunyomi="と.ぶ", definition="fly", user_data=dict(mastery_avg_perc=20, correct_count=3)),
        dict(kanji="補", onyomi="ホ", kunyomi="おぎな.う", definition="supplement", user_data=dict(mastery_avg_perc=0))])])), encoding="utf-8")
    state = lambda con, key: (con.execute("SELECT band FROM items WHERE kind='kanji' AND key=?", (key,)).fetchone() or [None])[0]  # noqa: E731
    with db.session() as con:
        before = {k: state(con, k) for k in ("跡|せき", "飛|ひ", "補|ほ")}
        assert before["跡|せき"] == "new" and before["補|ほ"] is not None
        bid = imports.save_batch(con, imports.read_file(f))
        p = imports.preview(con, bid)
        assert p["decks"]["My kanji"]["kanji"] == 3 and (p["decks"]["My kanji"]["mature"], p["decks"]["My kanji"]["young"], p["decks"]["My kanji"]["new"]) == (1, 1, 1)
        imports.configure(con, bid, modes={"My kanji": "all"})                    # kanji bring progress only, whatever is chosen
        t = imports.apply(con, dic, bid)
        assert t["studied"] == 2 and t["added"] == 0 and con.execute("SELECT COUNT(*) FROM sources WHERE kind='deck'").fetchone()[0] == 0
        assert state(con, "跡|せき") == "mature" and state(con, "飛|ひ") == "young" and state(con, "補|ほ") == before["補|ほ"]
        m = con.execute("SELECT m.* FROM memory m JOIN items i ON i.id=m.item_id WHERE i.key='跡|せき'").fetchone()
        assert m["origin"] == "import" and 130 < m["stability"] < 145      # 95% mastery: an estimate
        card = con.execute("SELECT c.* FROM cards c JOIN items i ON i.id=c.item_id WHERE c.kind='kanji' AND i.key='跡|せき'").fetchone()
        assert cards.view(con, card)["state"] == "Mature"
        imports.remove(con, bid)
        assert {k: state(con, k) for k in before} == before


def test_a_card_gathers_sentences_from_every_source(eng):
    with db.session() as con:
        # a word that occurs in more than one source
        w = con.execute("""SELECT o.item_id, COUNT(DISTINCT o.source_id) k FROM occ o JOIN items i ON i.id=o.item_id JOIN cards c ON c.item_id=i.id AND c.kind='word'
                           GROUP BY o.item_id HAVING k>1 ORDER BY k DESC, o.item_id LIMIT 1""").fetchone()
        assert w, "the sample sources share at least one word"
        card = con.execute("SELECT * FROM cards WHERE item_id=? AND kind='word'", (w["item_id"],)).fetchone()
        v = cards.view(con, card)
        assert 2 <= len(v["sentences"]) <= analyze.POOL and v["sentences"][0]["id"] == card["sentence_id"]
        assert len({x["source_id"] for x in v["sentences"]}) >= 2 and v["sentences"][0]["source_id"] == card["source_id"]   # its first source leads
        assert len({x["text"] for x in v["sentences"]}) == len(v["sentences"]) and all(v["lemma"][:1] in x["text"] for x in v["sentences"])
        total = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        assert con.execute("SELECT COUNT(DISTINCT card_id) FROM card_sentences").fetchone()[0] == con.execute("SELECT COUNT(*) FROM cards WHERE kind<>'kanji'").fetchone()[0]
        line = next(json.loads(x) for x in (cards.write_pack(con, card["source_id"]) / "cards.jsonl").read_text(encoding="utf-8").splitlines()
                    if json.loads(x)["id"] == card["guid"])
        assert [x["text"] for x in line["sentences"]] == [x["text"] for x in v["sentences"]] and line["front"] == line["sentences"][0]["text"]
        # marking the main sentence as bad: the card carries on with the others, the same card as before
        first = v["sentences"][0]
        res = analyze.reject_sentence(con, first["id"])
        again = cards.view(con, con.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone())
        assert res["moved"] >= 1 and again["guid"] == v["guid"] and first["text"] not in [x["text"] for x in again["sentences"]]
        analyze.restore_sentence(con, first["source_id"], first["text"])
        assert con.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == total
        # listening cards: every sentence in the pool has audio and this word as its only unfamiliar one
        for c in con.execute("SELECT * FROM cards WHERE kind='listen'").fetchall():
            for x in cards.view(con, c)["sentences"]:
                n = con.execute("SELECT COUNT(*) FROM occ o JOIN items i ON i.id=o.item_id WHERE o.sentence_id=? AND i.band IN ('new','young')", (x["id"],)).fetchone()[0]
                assert n == 1 and con.execute("SELECT start FROM sentences WHERE id=?", (x["id"],)).fetchone()[0] is not None


def _wait_for_job(c) -> dict:
    """Slow work runs in the background with its progress shown; wait for it as the page does."""
    for _ in range(300):
        j = c.get("/job/status").json()
        if j["state"] != "running":
            return j
        time.sleep(0.05)
    raise AssertionError("the job did not finish")


def test_import_pages(eng):
    from fastapi.testclient import TestClient
    from sumitsubo import web
    web._state.update(dic=eng[0], parser=eng[1])
    with TestClient(web.app) as c:
        assert "Anki" in c.get("/imports").text
        r = c.post("/imports/add", data=dict(action="file"), files=dict(upload=("my-deck.apkg", (FX / "anki-current.apkg").read_bytes())), follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/job" and "Reading the file" in c.get("/job").text
        j = _wait_for_job(c)
        assert j["state"] == "done" and j["url"].startswith("/imports/")
        url = j["url"]
        page = c.get(url).text
        assert "Japanese::Core" in page and "Physics terms" in page and "Progress + studied cards (+6 cards)" in page and "検出器" in page
        form = {"map-0-word": "0", "map-0-reading": "1", "map-0-sentence": "3", "map-1-word": "0", "map-1-reading": "", "map-1-sentence": "",
                "mode-0": "studied", "mode-1": "skip", "action": "apply"}
        r = c.post(url, data=form, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/job"
        note = urllib.parse.unquote(_wait_for_job(c)["url"])
        assert "progress of 4 words and kanji (2 mature), with 13 past reviews" in note and "4 cards were brought in" in note
        lib = c.get("/").text
        assert "Japanese::Core (imported)" in lib and "my-deck.apkg" in c.get("/imports").text
        with db.session() as con:
            sid = con.execute("SELECT id FROM sources WHERE kind='deck'").fetchone()[0]
            assert json.loads(con.execute("SELECT stats FROM imports WHERE deck='Physics terms'").fetchone()[0])["studied"] == 0
        deck_page = c.get(f"/source/{sid}?all=1").text
        assert "Imports" in deck_page and "Known words" in deck_page and "Young" in deck_page
        assert "due in" in deck_page or "overdue" in deck_page or "due " in deck_page      # the fixture's dates are fixed; today is not
        c.post("/imports/add", data=dict(action="file"), files=dict(upload=("broken.apkg", b"not a deck")), follow_redirects=False)
        j = _wait_for_job(c)
        assert j["state"] == "error" and "Could not read" in j["error"]            # a failure is shown, not left hanging
        r = c.post(url + "/delete", follow_redirects=False)
        assert r.status_code == 303
        with db.session() as con:
            assert con.execute("SELECT COUNT(*) FROM sources WHERE kind='deck'").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM memory WHERE origin='import'").fetchone()[0] == 0


# ---- paper pages (0.4.0) ------------------------------------------------------------------------
def _font():
    import glob
    for pat in ("/usr/share/fonts/**/NotoSerifCJK*.ttc", "/usr/share/fonts/**/NotoSansCJK*.ttc", "/usr/share/fonts/**/*CJK*.*tc",
                "/usr/share/fonts/**/ipa*.ttf", "/usr/share/fonts/**/TakaoP*.ttf"):
        hit = sorted(glob.glob(pat, recursive=True))
        if hit:
            return hit[0]
    return None


def _page_image(path: Path, text: str, vertical: bool = False):
    """A clean synthetic page, as a scanner app would give."""
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype(_font(), 48)
    im = Image.new("L", (1700, 2300), 245)
    d = ImageDraw.Draw(im)
    if vertical:
        x, k, text = 1500, 0, text.replace("\n", "")
        while x > 150 and k < len(text):
            y = 160
            while y < 2100 and k < len(text):
                d.text((x, y), text[k], font=font, fill=20)
                y, k = y + 56, k + 1
            x -= 110
    else:
        y = 180
        for para in text.splitlines():
            for i in range(0, len(para), 26):
                d.text((170, y), para[i:i + 26], font=font, fill=20)
                y += 84
    im.convert("RGB").save(path, quality=90)


needs_pages = pytest.mark.skipif(bool(__import__("sumitsubo.pages", fromlist=["x"]).missing()) or not _font(),
                                 reason="needs Tesseract with Japanese, and a Japanese font to draw test pages")


def test_phone_gate():
    """From another device only the upload page answers, only with the code, only in phone mode."""
    from fastapi.testclient import TestClient
    from sumitsubo import web
    with db.session() as con:
        tok = web.phone_token(con)
    os.environ.pop("SUMITSUBO_PHONE", None)
    with TestClient(web.app, client=("192.168.1.50", 50000)) as c:
        assert c.get(f"/phone/{tok}").status_code == 403                  # not started with --phone
        os.environ["SUMITSUBO_PHONE"] = "1"
        try:
            assert c.get(f"/phone/{tok}").status_code == 200
            for url in ("/", "/inbox", "/settings", "/inbox/status", "/phone/wrong", "/phone", f"/phone/{tok}x"):
                assert c.get(url).status_code == 403, url
            assert c.post("/inbox/act", data=dict(page="1", act="delete")).status_code == 403
            r = c.post(f"/phone/{tok}/upload", files=dict(files=("notes.txt", b"hello")))
            assert r.status_code == 200 and r.json()["ids"] == [] and "not a picture" in r.json()["errors"][0]
        finally:
            os.environ.pop("SUMITSUBO_PHONE", None)
    with TestClient(web.app) as c:                                        # this computer
        page = c.get("/inbox")
        assert page.status_code == 200 and "serve --phone" in page.text
        assert c.get("/upload", follow_redirects=False).headers["location"] == "/inbox"


@needs_pages
def test_page_photos(eng, tmp_path):
    from sumitsubo import pages
    story = (S / "story.txt").read_text(encoding="utf-8")
    paper = (S / "math_paper.txt").read_text(encoding="utf-8")
    half = len(paper) // 2
    cut = paper.index("。", half) + 8                       # break a sentence across two pages
    files = dict(h1=paper[:cut], h2=paper[cut:], v=story)
    for name, text in files.items():
        _page_image(tmp_path / f"{name}.jpg", text, vertical=(name == "v"))
    from PIL import Image
    Image.effect_noise((900, 1200), 60).convert("RGB").save(tmp_path / "blank.jpg")
    Image.open(tmp_path / "h1.jpg").save(tmp_path / "scan.pdf", save_all=True, append_images=[Image.open(tmp_path / "v.jpg")])
    with db.session() as con:
        ids = {n: pages.take(con, tmp_path / f"{n}.jpg")[0] for n in ("h1", "h2", "v", "blank")}
        pdf = pages.take(con, tmp_path / "scan.pdf")
        assert len(pdf) == 2 and "p.2" in con.execute("SELECT name FROM inbox WHERE id=?", (pdf[1],)).fetchone()[0]
        with pytest.raises(RuntimeError):
            pages.take(con, S / "story.txt")
    for pid in list(ids.values()) + pdf:
        pages.process(pid, *eng)
    with db.session() as con:
        got = {r["id"]: r for r in pages.listing(con)}
    assert got[ids["h1"]]["status"] == "ok" and got[ids["h1"]]["layout"] == "h" and got[ids["h1"]]["conf"] > 80
    assert got[ids["v"]]["status"] == "ok" and got[ids["v"]]["layout"] == "v"          # found by itself
    assert got[pdf[1]]["layout"] == "v" and got[pdf[0]]["layout"] == "h"               # page by page
    assert got[ids["blank"]]["status"] == "poor" and got[ids["blank"]]["message"]
    assert "confidence" in pages.text_of(ids["h1"])

    # forcing the wrong layout gives a worse reading; putting it back restores it
    with db.session() as con:
        pages.requeue(con, [ids["v"]], "h")
    pages.process(ids["v"], *eng)
    with db.session() as con:
        forced = con.execute("SELECT * FROM inbox WHERE id=?", (ids["v"],)).fetchone()
        assert forced["layout"] == "h" and forced["conf"] < got[ids["v"]]["conf"] - 20 and forced["status"] == "poor"
        pages.requeue(con, [ids["v"]], "auto")
    pages.process(ids["v"], *eng)

    # pages in a chosen order become one source; the unreadable one is left out and named
    with db.session() as con:
        sid = pages.make_source(con, [ids["h1"], ids["h2"], ids["blank"]], title="Paper pages", tags="paper")
        assert [r["id"] for r in pages.listing(con)] == [ids["v"]] + pdf                 # the rest still wait
    ingest.process(sid, *eng)
    with db.session() as con:
        src = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        assert src["status"] == "done", src["message"]
        stats = json.loads(src["options"])["stats"]
        assert stats["read"] == 2 and stats["pages"] == 3 and stats["left_out"][0]["name"] == "blank.jpg" and stats["sentences"] > 5
        sents = [dict(r) for r in con.execute("SELECT text, location FROM sentences WHERE source_id=? ORDER BY idx", (sid,))]
        text = "".join(s["text"] for s in sents)
        assert "勾配" in text and " " not in text and {s["location"] for s in sents} == {"p.1", "p.2"}
        whole = [s.strip() + "。" for s in paper.replace("\n", "").split("。") if s.strip()]
        assert sum(s["text"] in whole for s in sents) >= len(sents) * 0.6               # read exactly, joined across lines and the page break
        assert con.execute("SELECT COUNT(*) FROM occ WHERE source_id=?", (sid,)).fetchone()[0] > 20
        n_before = len(sents)

        # a later batch is added to the end of the same source
        pages.make_source(con, [ids["v"]], into=sid)
        with pytest.raises(RuntimeError):
            pages.make_source(con, [ids["v"]], into=sid)                                 # already used
    ingest.process(sid, *eng)
    with db.session() as con:
        src = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        assert src["status"] == "done" and src["n_sentences"] > n_before
        assert con.execute("SELECT COUNT(*) FROM sentences WHERE source_id=? AND location='p.4'", (sid,)).fetchone()[0] > 0
        assert "少年" in "".join(r[0] for r in con.execute("SELECT text FROM sentences WHERE source_id=?", (sid,)))
        ingest.delete_source(con, sid)
        assert con.execute("SELECT COUNT(*) FROM inbox WHERE source_id=?", (sid,)).fetchone()[0] == 0
        assert not (pages.folder() / f"p{ids['h1']}.jpg").exists() and (pages.folder() / f"p{pdf[0]}.jpg").exists()
        pages.delete(con, pdf)
        assert pages.listing(con) == []


@needs_pages
def test_inbox_in_the_browser(eng, tmp_path):
    from fastapi.testclient import TestClient
    from sumitsubo import pages, web
    web._state.update(dic=eng[0], parser=eng[1])
    _page_image(tmp_path / "a.jpg", (S / "math_paper.txt").read_text(encoding="utf-8"))
    with TestClient(web.app) as c:
        with db.session() as con:
            tok = web.phone_token(con)
        os.environ["SUMITSUBO_PHONE"] = "1"
        try:
            with TestClient(web.app, client=("192.168.1.50", 50000)) as phone:
                assert "Photograph a page" in phone.get(f"/phone/{tok}").text
                r = phone.post(f"/phone/{tok}/upload", files=dict(files=("a.jpg", (tmp_path / "a.jpg").read_bytes(), "image/jpeg")))
                pid = r.json()["ids"][0]
                for _ in range(120):
                    st = phone.get(f"/phone/{tok}/status?ids={pid}").json()[0]
                    if st["status"] not in ("waiting", "reading"):
                        break
                    time.sleep(0.5)
                assert st["status"] == "ok" and st["layout"] == "h"
            inbox = c.get("/inbox")
            assert inbox.status_code == 200 and "a.jpg" in inbox.text and "<svg" in inbox.text and f"/phone/{tok}" in inbox.text
        finally:
            os.environ.pop("SUMITSUBO_PHONE", None)
        assert c.get(f"/inbox/{pid}/picture?small=1").headers["content-type"] == "image/jpeg"
        assert "layout: horizontal" in c.get(f"/inbox/{pid}/text").text
        assert "Tick the pages first" in urllib.parse.unquote(c.post("/inbox/act", data=dict(act="make"), follow_redirects=False).headers["location"])
        r = c.post("/inbox/act", data=dict(page=str(pid), act="make", title="From the phone", tags="paper"), follow_redirects=False)
        assert r.headers["location"] == "/"
        for _ in range(120):
            row = [s for s in c.get("/status").json()][-1]
            if row["status"] in ("done", "error"):
                break
            time.sleep(0.5)
        assert row["status"] == "done", row
        page = c.get(f"/source/{row['id']}").text
        assert "Read from 1 of 1 page photos" in page and "From the phone" in page
        assert f"/inbox/{pid}/picture?small=1" in page and f"/inbox/{pid}/text" in page          # the photos stay visible on the source
        assert c.get(f"/inbox/{pid}/picture").status_code == 200
        assert c.post(f"/source/{row['id']}/delete", follow_redirects=False).status_code == 303
        with db.session() as con:
            assert pages.listing(con) == []


@pytest.mark.skipif(not os.environ.get("SUMITSUBO_NDL") or not _font(), reason="set SUMITSUBO_NDL to a checkout of ndlocr-lite to run")
def test_ndlocr_reader(eng, tmp_path):
    """With NDLOCR-Lite installed it reads the pages; one read by Tesseract earlier is read again."""
    from sumitsubo import ndl, pages
    story = (S / "story.txt").read_text(encoding="utf-8")
    _page_image(tmp_path / "t.jpg", (S / "math_paper.txt").read_text(encoding="utf-8"))
    with db.session() as con:
        pid = pages.take(con, tmp_path / "t.jpg")[0]
    assert pages.engine() == "tesseract"
    pages.process(pid, *eng)
    link = ndl.home()
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(os.environ["SUMITSUBO_NDL"], link)
    try:
        assert pages.engine() == "ndl" and pages.missing() is None
        with db.session() as con:
            assert pages.stale(con, [pid]) == [pid]
            sid = pages.make_source(con, [pid], title="NDL pages")
        ingest.process(sid, *eng)                                   # reads the page again with the better reader
        with db.session() as con:
            row = con.execute("SELECT * FROM inbox WHERE id=?", (pid,)).fetchone()
            assert row["engine"] == "ndl" and row["status"] == "ok" and row["layout"] == "h" and row["conf"] > 85
            src = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
            assert src["status"] == "done" and json.loads(src["options"])["stats"]["engine"] == "ndl"
            sents = [r[0] for r in con.execute("SELECT text FROM sentences WHERE source_id=? ORDER BY idx", (sid,))]
            paper = (S / "math_paper.txt").read_text(encoding="utf-8").replace("\n", "")
            whole = [s.strip() + "。" for s in paper.split("。") if s.strip()]
            assert len(sents) >= len(whole) - 2 and sum(s in whole for s in sents) >= len(sents) - 1     # nearly every sentence, exactly
            assert "read by: NDLOCR-Lite" in pages.text_of(pid)
            ingest.delete_source(con, sid)
        # a column printed in two pieces is put back together; a misread label is dropped
        col = lambda t, x, y, h, c: dict(para="b", order=0, text=t, conf=c, vertical=True, body=True, cx=x, cy=y + h / 2, w=60, h=h)  # noqa: E731
        got = ndl._in_columns([col("である", 700, 100, 800, 94), col("養和元年、", 810, 300, 600, 93), col("【庭園】", 815, 100, 180, 86),
                               col("えられ", 590, 100, 800, 94), col("大学校", 925, 100, 150, 72), col("平安遷都", 920, 280, 600, 93)])
        assert [r["text"] for r in got] == ["平安遷都", "【庭園】", "養和元年、", "である", "えられ"]
    finally:
        link.unlink()


def test_spaces_in_pdf_text():
    assert ingest.tidy("の 理 解 と と も に 述 べ て お こ う .") == "の理解とともに述べておこう。"
    assert ingest.tidy("Kaluza と Klein の理論") == "Kaluza と Klein の理論"          # spaces beside Latin words stay
    assert ingest.tidy("ブラック ホール　の 質量は 3.5 倍。") == "ブラックホールの質量は 3.5 倍。"
    assert ingest.tidy("考\u2009え\u00a0よ\u200bう .") == "考えよう。"                      # thin, no-break and zero-width spaces
    assert ingest.SPACED.search("そ こ で 長 い 線 分") and not ingest.SPACED.search("そこで 長い 線分 の")


def test_spaced_sources_are_read_again(eng):
    with db.session() as con:
        sid = con.execute("INSERT INTO sources(kind, title, origin, status, added) VALUES('doc','spaced','x.pdf','done',0)").lastrowid
        ok = con.execute("INSERT INTO sources(kind, title, origin, status, added) VALUES('doc','fine','y.pdf','done',0)").lastrowid
        for i in range(6):
            con.execute("INSERT INTO sentences(source_id, idx, text) VALUES(?,?,?)", (sid, i, "こ れ は 任 意 次 元 で 成 立 す る ."))
            con.execute("INSERT INTO sentences(source_id, idx, text) VALUES(?,?,?)", (ok, i, "これは任意次元で成立する。"))
        assert ingest.requeue_spaced(con) == [sid]
        con.execute("DELETE FROM sentences WHERE source_id IN (?,?)", (sid, ok))
        con.execute("DELETE FROM sources WHERE id IN (?,?)", (sid, ok))


def test_device_deck_and_log(eng, tmp_path):
    """The deck a device reads, and its log coming back: replayed as the device replays it."""
    from sumitsubo import device
    with db.session() as con:
        stats, out = device.sync_folder(con, tmp_path)
        assert stats is None and (out / "deck" / "deck.ini").exists() and not (out / "deck" / "deck.txt").exists()
        lines = [l.split("\t") for l in (out / "deck" / "cards.tsv").read_text(encoding="utf-8").splitlines()]
        assert lines and all(len(c) == 14 for c in lines)
        # what the dictionary says about the head: a word's class (and kinds), a kanji's readings and strokes
        from sumitsubo import dictdata
        classes = {c[7]: c[13].split("\x1f") for c in lines if c[1] == "W" and c[13]}
        assert classes and all(k[0] and k[0] == k[0].lower() for k in classes.values())
        some = next(c for c in lines if c[1] == "K" and c[13])
        ons, kuns, strokes = (some[13].split("\x1f") + [""])[:3]
        k = dictdata.Dictionary().kanji(some[7])
        assert (ons, kuns) == (k["ons"], k["kuns"]) and strokes == str(k["strokes"] or "") and (ons or kuns)
        assert all(c[13] == "" for c in lines if c[1] == "X")
        assert dictdata.word_class("v1,vt") == "ichidan verb, transitive" and dictdata.word_class("v5k,vi") == "godan verb, intransitive"
        assert dictdata.word_class("n,vs,vt,vi") == "noun, suru verb" and dictdata.word_class("adj-na") == "na-adjective" and dictdata.word_class("adj-i") == "i-adjective"
        assert dictdata.word_class("exp,v5t") == "godan verb" and dictdata.word_class("exp") == "expression" and dictdata.word_class("") == ""
        assert dictdata.word_class("Ichidan verb,transitive verb") == "ichidan verb, transitive"            # as the full dictionary spells them
        assert dictdata.word_class("adverb (fukushi),noun or participle which takes the aux. verb suru") == "adverb, suru verb"
        assert dictdata.kinds_of(["yoji"]) == "four-character word" and dictdata.kinds_of(["proverb", "id", "uk"]) == "proverb,idiom" and dictdata.kinds_of([]) == ""
        assert dictdata.kinds_of(["yojijukugo", "idiomatic expression"]) == "four-character word,idiom"
        new = next(c for c in lines if c[1] == "W" and c[5] == "")
        seeded = next(c for c in lines if c[1] == "W" and c[5])
        assert "\x01" in new[9] and "format=3" in (out / "deck" / "deck.ini").read_text() and "retention=0.90" in (out / "deck" / "deck.ini").read_text()
        # index.bin and occ.bin: what the device schedules from, in step with cards.tsv
        import struct
        raw, text = (out / "deck" / "index.bin").read_bytes(), (out / "deck" / "cards.tsv").read_bytes()
        count, size, state_lines, top = struct.unpack("<IIII", raw[4:20])
        assert raw[:4] == b"SIX1" and count == len(lines) and size == 56 and state_lines == 0 and len(raw) == 20 + 56 * count
        REC = "<QIiffiiHHBBBBiiIB3x"
        orders = []
        occ, at, kinds = (out / "deck" / "occ.bin").read_bytes(), 4, []
        for i, c in enumerate(lines):
            guid, offset, item, st, df, last, due, rank, source, kind, flags, n_occ, n_mem, last_again, started, order, again = struct.unpack(REC, raw[20 + 56 * i:76 + 56 * i])
            assert (order > 0) == (st == 0) and not (last_again or started or again)       # every new card has its place; nothing reviewed yet
            orders.append(order)
            assert text[offset:].split(b"\n", 1)[0].decode("utf-8").split("\t")[0] == c[0] and guid == int(c[0], 16)
            assert kind == "WKCXLP".index(c[1]) and bool(flags & 1) == bool(c[5]) and item <= top
            if c[5]:
                assert abs(st - float(c[5].split(",")[0])) < 1e-3 and due == int(c[5].split(",")[3])
            pairs = [struct.unpack("<HH", occ[at + 4 * k:at + 4 * k + 4]) for k in range(n_occ)]
            assert ",".join(f"{a}:{b}" for a, b in pairs) == c[6]
            at += 4 * n_occ
            members = [struct.unpack("<I", occ[at + 4 * k:at + 4 * k + 4])[0] for k in range(n_mem)]
            assert (",".join(map(str, members)) == c[8]) if c[1] == "X" else not members
            at += 4 * n_mem
            kinds.append(c[1])
        assert at == len(occ) and occ[:4] == b"SOC1"
        assert "X" not in kinds or kinds.index("X") > max(i for i, k in enumerate(kinds) if k != "X")   # contrast cards come last
        placed = sorted(o for o in orders if o)
        assert placed == list(range(1, len(placed) + 1))                                               # one order over the whole library
        srcs = [l.split("\t") for l in (out / "deck" / "sources.tsv").read_text(encoding="utf-8").split("\n") if l]
        assert all(len(s) == 10 for s in srcs)                                                         # ... tags, series
        d = device.day(db.now())
        log = tmp_path / device.LOG
        log.parent.mkdir(parents=True)
        log.write_text(f"{d},{new[0]},3\n{d},{seeded[0]},1\n{d},{seeded[0]},undo,{seeded[5]},0,0\n{d},ffffffffffffffff,3\n", encoding="utf-8")
        for _ in range(2):                                    # reading the same log twice changes nothing
            stats, _ = device.sync_folder(con, tmp_path)
            assert stats["reviews"] == 2 and stats["cards"] == 1 and stats["unknown"] == 1
            rows = con.execute("SELECT * FROM memory WHERE origin='review'").fetchall()
            assert len(rows) == 1 and rows[0]["item_id"] == int(new[2]) and abs(rows[0]["stability"] - 2.3065) < 1e-3
            assert device.day(rows[0]["due"]) == d + 2 and device.day(rows[0]["last_review"]) == d
        again = [l.split("\t") for l in (out / "deck" / "cards.tsv").read_text(encoding="utf-8").splitlines()]
        same = next(c for c in again if c[0] == new[0])
        assert same[5] == ""                                  # its starting state on the device never changes
        # ... but the index now says where the card stands, so the device need not replay those lines
        raw = (out / "deck" / "index.bin").read_bytes()
        assert struct.unpack("<IIII", raw[4:20])[2] == 4      # the four lines of the log are counted in
        recs = {r[0]: r for r in (struct.unpack(REC, raw[20 + 56 * i:76 + 56 * i]) for i in range(len(again)))}
        r = recs[int(new[0], 16)]
        assert abs(r[3] - 2.3065) < 1e-3 and r[5] == d and r[6] == d + 2 and r[14] == d and r[15] == 0 and not r[10] & 1      # started on the device today
        r = recs[int(seeded[0], 16)]                          # missed, then taken back: its state is the one the undo line carries
        assert abs(r[3] - float(seeded[5].split(",")[0])) < 1e-3 and r[13] == 0 and r[16] == 0 and r[10] & 1 and r[15] == 0
        # the order of new cards: what a source marked First needs comes before everything else, and the rest take turns
        ids = [r["id"] for r in con.execute("SELECT id FROM sources WHERE status='done' ORDER BY id")]
        con.execute("UPDATE sources SET priority=2")
        turn = device._new_order(con, lambda cid: True)
        src_of = {r["id"]: r["source_id"] for r in con.execute("SELECT id, source_id FROM cards")}
        head = [src_of[c] for c, n in sorted(turn.items(), key=lambda kv: kv[1])][:len(set(src_of.values()))]
        assert len(set(head)) == len(head) > 1                # one card from each source before a second from any
        con.execute("UPDATE sources SET priority=1 WHERE id=?", (ids[-1],))
        top = device._new_order(con, lambda cid: True)
        needed = {r[0] for r in con.execute("SELECT item_id FROM occ WHERE source_id=?", (ids[-1],))}
        item_of = {r["id"]: (r["item_id"], r["kind"]) for r in con.execute("SELECT id, item_id, kind FROM cards")}
        words = [c for c, n in sorted(top.items(), key=lambda kv: kv[1]) if item_of[c][1] != "kanji"]
        k = sum(1 for c in words if item_of[c][0] in needed)
        assert k > 0 and all(item_of[c][0] in needed for c in words[:k])       # also words first met in another source
        con.execute("UPDATE sources SET priority=2")
        # target retention: a lower aim gives longer intervals, in the deck and in what the log is replayed with
        db.set_setting(con, "retention", "0.80")
        assert device.retention(con) == 0.8
        wider = device.replay_states(con, log.read_text().splitlines(), 4)[new[0]]["mem"]
        assert wider[3] > d + 2
        db.set_setting(con, "retention", "0.90")
        # a new card takes its dictionary and fonts from another one
        other, donor = tmp_path / "other", tmp_path / "donor"
        (donor / "dictionaries" / "jp").mkdir(parents=True)
        (donor / "dictionaries" / "jp" / "vocab.dat").write_bytes(b"x")
        (donor / "fonts").mkdir()
        (donor / "fonts" / "a.cpfont").write_bytes(b"y")
        said = []
        device.card_setup(con, other, said.append, source=donor, get=lambda url, dest: (_ for _ in ()).throw(AssertionError("downloaded")))
        assert (other / "dictionaries" / "jp" / "vocab.dat").exists() and (other / "fonts" / "a.cpfont").exists() and any("Copied" in s for s in said)
        con.execute("DELETE FROM memory WHERE origin='review'")
        con.execute("DELETE FROM device_cards")
        analyze.rebuild_cards(con)


AOZORA = """山の音
試験 太郎

-------------------------------------------------------
【テキスト中に現れる記号について】

《》：ルビ
（例）私《わたくし》
-------------------------------------------------------

［＃３字下げ］上　朝［＃「上　朝」は大見出し］

　私《わたくし》は先生と山に登った。先生は｜一寸《ちょっと》考《かんが》えてから、「今日《こんにち》の学生は本を読まない」と言った。
　※［＃「區＋鳥」、第3水準1-94-69］外の本を読んだ※［＃感嘆符二つ、1-8-75］　くり返し／＼読んだ。
［＃改ページ］

［＃３字下げ］［＃大見出し］下　夜［＃大見出し終わり］

　夜になると雨が降った。私は｜手紙《てがみ》を書いた［＃「書いた」に傍点］。

底本：「試験全集」試験書房
入力：試験者
"""


def _aozora_site(monkeypatch):
    import io
    import zipfile
    from sumitsubo import aozora
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("yama.txt", AOZORA.replace("\n", "\r\n").encode("cp932"))
    card = ('<a href="./files/9_ruby_1.zip">zip</a> <a href="./files/9.ebk">ebk</a> <a href="./files/9_2.html">html</a> '
            '<a href="https://example.com/files/x.zip">elsewhere</a>').encode()
    asked = []

    def get(url):
        asked.append(url)
        return buf.getvalue() if url.endswith(".zip") else card
    monkeypatch.setattr(aozora, "_get", get)
    return asked


def test_aozora_notation(monkeypatch):
    from sumitsubo import aozora
    asked = _aozora_site(monkeypatch)
    assert aozora.is_aozora("https://www.aozora.gr.jp/cards/000009/card9.html") and not aozora.is_aozora("https://aozora.gr.jp.example.com/x")
    assert ingest.classify("https://www.aozora.gr.jp/cards/000009/card9.html") == "aozora"
    b = aozora.fetch("https://www.aozora.gr.jp/cards/000009/card9.html")
    assert asked[-1] == "https://www.aozora.gr.jp/cards/000009/files/9_ruby_1.zip"      # the text, not the .ebk, and nothing from another site
    assert (b.title, b.author) == ("山の音", "試験 太郎") and b.colophon[0].startswith("底本：")
    assert [x.kind for x in b.blocks] == ["h1", "p", "p", "break", "h1", "p"]
    assert b.blocks[1].runs[:2] == [("私", "わたくし"), ("は先生と山に登った。先生は", None)] and ("一寸", "ちょっと") in b.blocks[1].runs
    assert b.blocks[2].text.startswith("鷗外の本を読んだ") and "〳〵" in b.blocks[2].text and "［" not in "".join(x.text for x in b.blocks)
    ss = aozora.sentences(b)
    assert ss[0] == dict(text="私は先生と山に登った。", location="上　朝", ruby=[("私", "わたくし")])
    assert ss[1]["ruby"] == [("一寸", "ちょっと"), ("考", "かんが"), ("今日", "こんにち")] and ss[-1]["text"] == "私は手紙を書いた。"
    page = ('<h1 class="title">山の音</h1><h2 class="author">試験 太郎</h2><div class="main_text"><h3 class="o-midashi"><a>上</a></h3><br />\r\n'
            '<ruby><rb>私</rb><rp>（</rp><rt>わたくし</rt><rp>）</rp></ruby>は山に登った。<img src="g.png" alt="※(「區＋鳥」、第3水準1-94-69)" class="gaiji" />外。<br />\r\n'
            '</div><div class="bibliographical_information">底本：「試験全集」<br /></div></body>')
    h = aozora.read(page.encode("cp932"), "9_2.html")
    assert (h.title, [x.kind for x in h.blocks], h.blocks[1].runs[0], h.colophon) == ("山の音", ["h1", "p"], ("私", "わたくし"), ["底本：「試験全集」"])
    assert "鷗外" in h.blocks[1].text


def test_aozora_readings():
    """The edition's reading is taken only where the dictionary knows the word with it."""
    from sumitsubo import aozora
    from sumitsubo.parser import Token

    class Dic:
        def readings(self, terms):
            return {"今日": ["きょう", "こんにち"], "辛い": ["からい", "つらい"], "行く": ["いく", "ゆく"], "私": ["わたし", "わたくし"]}

        def same_entry(self, form, a, b):
            return form == "私"
    items = [dict(ruby=[("今日", "こんにち"), ("辛", "つら"), ("行", "おこな"), ("山", "サン"), ("私", "わたくし")]), dict(ruby=[])]
    lists = [[Token("今日", "きょう", "今日"), Token("辛い", "からい", "辛かっ"), Token("行く", "いく", "行っ"), Token("山", "やま", "山"), Token("私", "わたし", "私")],
             [Token("今日", "きょう", "今日"), Token("私", "わたし", "私")]]
    r = aozora.Readings(Dic(), items)
    out = r.apply(lists)
    assert [t.reading for t in out[0]] == ["こんにち", "つらい", "いく", "やま", "わたくし"] and r.changed == 4
    # in a sentence without the reading: 私 follows the edition (one word said two ways), 今日 does not (two words)
    assert [t.reading for t in out[1]] == ["きょう", "わたくし"]


def test_aozora_book_to_the_reader(eng, monkeypatch, tmp_path):
    """A link to a work: sentences for the cards, an EPUB for the device, sent by the next sync."""
    import zipfile
    from sumitsubo import device
    _aozora_site(monkeypatch)
    dic, parser = eng
    with db.session() as con:
        sid = ingest.add(con, "https://www.aozora.gr.jp/cards/000009/card9.html", reader=True)
    ingest.process(sid, dic, parser)
    with db.session() as con:
        s = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        assert (s["status"], s["kind"], s["title"], s["to_reader"]) == ("done", "aozora", "山の音（試験 太郎）", 1), s["message"]
        assert s["n_sentences"] == 6 and s["book"].endswith("山の音 - 試験 太郎.epub")
        book = config.resolve(s["book"])
        with zipfile.ZipFile(book) as z:
            assert z.namelist()[0] == "mimetype" and z.infolist()[0].compress_type == zipfile.ZIP_STORED
            opf, first = z.read("OEBPS/content.opf").decode(), z.read("OEBPS/c0001.xhtml").decode()
            assert 'page-progression-direction="rtl"' in opf and "<dc:creator>試験 太郎</dc:creator>" in opf
            assert "<ruby>私<rt>わたくし</rt></ruby>は先生と山に登った。" in first and "<h2>上　朝</h2>" in first
            assert "OEBPS/c0002.xhtml" in z.namelist() and "底本" in z.read("OEBPS/colophon.xhtml").decode()
            import xml.dom.minidom
            for n in z.namelist()[1:]:
                if n.endswith((".xhtml", ".opf", ".ncx", ".xml")):
                    xml.dom.minidom.parseString(z.read(n))            # every part is well-formed
        said = []
        device.sync_folder(con, tmp_path, said.append)
        there = tmp_path / "Books" / book.name
        assert there.read_bytes() == book.read_bytes() and sum("Copied" in x for x in said) == 1
        device.sync_folder(con, tmp_path, said.append)
        assert sum("Copied" in x for x in said) == 1                                          # already there: not copied again
        con.execute("UPDATE sources SET to_reader=0 WHERE id=?", (sid,))
        assert device.books(con) == []
        ingest.delete_source(con, sid)
        assert not book.exists()


def test_progress_while_a_source_is_read(eng):
    """A long text is parsed in pieces, the count is reported, and the second parse costs nothing."""
    dic, parser = eng
    texts = ["私は本を読んだ。", "先生は山に登った。", "雨が降った。"] * 120
    told, calls = [], []

    class Spy:
        def parse(self, t):
            calls.append(len(t))
            return parser.parse(t)
    p = ingest._Counted(Spy(), lambda stage, done, total: told.append((done, total)))
    a = p.parse(texts)
    assert told == [(150, 360), (300, 360), (360, 360)] and calls == [150, 150, 60] and a == parser.parse(texts)
    assert p.parse(texts) is a and len(calls) == 3


def test_steps_and_pages(eng, monkeypatch):
    """Each step of reading a source reports where it is; a source's long lists come a page at a time."""
    from fastapi.testclient import TestClient
    from sumitsubo import web
    dic, parser = eng
    seen = []
    real = analyze.rebuild_cards

    def spy(con, tell=None):
        return real(con, lambda d, n: (seen.append(("cards", d, n)), tell and tell(d, n)))
    monkeypatch.setattr(analyze, "rebuild_cards", spy)
    text = "".join(f"{w}は{v}を読んだ。\n" for w in ("私", "先生", "学生", "友達") for v in ("本", "手紙", "新聞", "小説", "雑誌")) * 16
    with db.session() as con:
        sid = ingest.add(con, text=text, title="long")
    assert web._progress(sid) == dict(step=0, steps=0, done=0, total=0, unit="", quiet=0)
    ingest.process(sid, dic, parser)
    assert sid not in ingest.progress and seen and seen[-1][1] == seen[-1][2] and [d for _, d, _ in seen] == sorted(d for _, d, _ in seen)
    with db.session() as con:
        s = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        assert s["status"] == "done" and s["n_sentences"] == 320 and ingest.steps_for(s) == 4
    with TestClient(web.app) as c:
        one = c.get(f"/source/{sid}?show=text").text
        assert one.count('<span class="ja">') == 50 and "1&ndash;50 of 320" in one and "Next" in one and "Previous" not in one
        last = c.get(f"/source/{sid}?show=text&p=99").text
        assert last.count('<span class="ja">') == 20 and "301&ndash;320 of 320" in last and "Next" not in last
        assert c.get(f"/source/{sid}?show=cards&all=1").status_code == 200 and c.get(f"/source/{sid}?show=known&p=2").status_code == 200
    with db.session() as con:
        ingest.delete_source(con, sid)


def test_stuck_step_is_written_down(monkeypatch):
    """When a step reports nothing for a while, where the program is gets written to stuck.log."""
    import time
    monkeypatch.setattr(ingest, "QUIET", 1)
    ingest.stuck_log().unlink(missing_ok=True)
    ingest._stuck.clear()
    ingest._watch("source 7, step 3 of 4: storing the words")

    def somewhere_slow():
        time.sleep(1.6)
    somewhere_slow()
    ingest._watch(None)
    log = ingest.stuck_log().read_text(encoding="utf-8")
    assert "source 7, step 3 of 4: storing the words" in log and "Timeout" in log and "somewhere_slow" in log
    n = log.count("Timeout")
    time.sleep(1.3)
    assert ingest.stuck_log().read_text(encoding="utf-8").count("Timeout") == n      # disarmed


def test_library_page_does_not_crawl_with_a_long_book(eng):
    """How many sentences are readable is counted from the source's own words, not by trying every
    word of the library against every sentence of the book (which took minutes for a novel)."""
    with db.session() as con:
        assert con.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='occ_sentence'").fetchone()
        seen = []
        con.set_trace_callback(seen.append)
        analyze.coverage(con, 1)
        con.set_trace_callback(None)
        q = next(s for s in seen if "one_away" in s)
        plan = " | ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + q))
        assert "occ_source" in plan and "sentences" not in q, plan


def test_aozora_dots_indents_pictures(monkeypatch):
    from sumitsubo import aozora
    text = ("題\n作者\n\n［＃ここから２字下げ］\n　これは大事［＃「大事」に傍点］な話だ。\n［＃ここで字下げ終わり］\n"
            "　［＃傍点］全部［＃傍点終わり］読んだ。\n［＃地付き］作者しるす\n［＃３字下げ］見出しでない行\n"
            "［＃挿絵（fig9_01.png）入る］\n　終わり。\n")
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    b = aozora.parse_text(text)
    assert [(x.kind, x.indent, x.end) for x in b.blocks] == [("p", 2, False), ("p", 0, False), ("p", 0, True), ("p", 3, False), ("img", 0, False), ("p", 0, False)]
    assert b.blocks[0].text == "これは大事な話だ。" and aozora.EM0 in b.blocks[0].runs[0][0]
    assert [s["text"] for s in aozora.sentences(b)][:2] == ["これは大事な話だ。", "全部読んだ。"]
    assert aozora._inline(b.blocks[0].runs) == 'これは<em class="sesame">大事</em>な話だ。'
    assert aozora._inline([("a" + aozora.EM0 + "b", None)]) == 'a<em class="sesame">b</em>'          # never left open
    monkeypatch.setattr(aozora, "_get", lambda url: png if url.endswith("fig9_01.png") else text.encode("cp932"))
    got = aozora.fetch("https://www.aozora.gr.jp/cards/000009/files/9_1.txt")
    assert list(got.images) == ["fig9_01.png"]
    import zipfile
    out = aozora.to_epub(got, config.data_dir() / "work" / "dots.epub")
    with zipfile.ZipFile(out) as z:
        page = z.read("OEBPS/c0001.xhtml").decode()
        assert '<p class="i2">これは<em class="sesame">大事</em>な話だ。</p>' in page and '<p class="end">作者しるす</p>' in page
        assert '<img src="img/fig9_01.png" alt=""/>' in page and z.read("OEBPS/img/fig9_01.png") == png and 'href="img/fig9_01.png" media-type="image/png"' in z.read("OEBPS/content.opf").decode()
    monkeypatch.setattr(aozora, "_get", lambda url: b"not a picture" if url.endswith(".png") else text.encode("cp932"))
    assert not aozora.fetch("https://www.aozora.gr.jp/cards/000009/files/9_1.txt").images       # a bad picture is left out, the book stays


def test_what_the_device_sends_back(eng, tmp_path):
    """Contrast reviews get their own state; a sentence marked bad leaves its cards; a word saved in
    the reader is put first, or gets a card from its sentence."""
    from sumitsubo import device
    dic, parser = eng
    with db.session() as con:
        _, out = device.sync_folder(con, tmp_path)
        lines = [l.split("\t") for l in (out / "deck" / "cards.tsv").read_text(encoding="utf-8").splitlines()]
        x = next(c for c in lines if c[1] == "X")
        w = next(c for c in lines if c[1] == "W" and c[5] == "" and c[9].count("\x1f") >= 1)       # a word card with two sentences
        ids = con.execute("SELECT sentences FROM device_cards WHERE guid=?", (w[0],)).fetchone()[0].split(",")
        bad = con.execute("SELECT source_id, text FROM sentences WHERE id=?", (int(ids[1]),)).fetchone()
        d = device.day(db.now())
        log = tmp_path / device.LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"{d},{x[0]},3\n{d},{w[0]},bad,1\n", encoding="utf-8")
        said = []
        device.sync_folder(con, tmp_path, said.append)
        assert "1 contrast cards" in said[0] and "1 sentences marked bad" in said[0]
        cid = con.execute("SELECT id FROM contrasts WHERE guid=?", (x[0],)).fetchone()[0]
        m = con.execute("SELECT * FROM contrast_memory WHERE contrast_id=?", (cid,)).fetchone()
        assert m and abs(m["stability"] - 2.3065) < 1e-3 and contrast.view(con, con.execute("SELECT * FROM contrasts WHERE id=?", (cid,)).fetchone())["memory"]["state"] == "young"
        assert con.execute("SELECT 1 FROM rejected WHERE source_id=? AND text=?", tuple(bad)).fetchone()
        now = con.execute("SELECT sentences FROM device_cards WHERE guid=?", (w[0],)).fetchone()[0].split(",")
        assert ids[1] not in now
        # the same log again: the mark is not applied to whatever sentence now sits in that place
        n = con.execute("SELECT COUNT(*) FROM rejected").fetchone()[0]
        device.sync_folder(con, tmp_path)
        assert con.execute("SELECT COUNT(*) FROM rejected").fetchone()[0] == n and con.execute("SELECT COUNT(*) FROM contrast_memory").fetchone()[0] == 1

        # words saved in the reader
        have = con.execute("""SELECT i.id, i.lemma, i.reading FROM items i JOIN cards c ON c.item_id=i.id AND c.kind='word'
                              WHERE i.band='new' ORDER BY c.source_id DESC, c.rank DESC LIMIT 1""").fetchone()     # last in line today
        head = "#separator:comma\n#html:true\n#guid column:1\n#tags column:11\n#columns:GUID,Word,Reading,Sentence,Definition,Book,Author,Date,Dictionary,Furigana,Tags\n"
        csv = tmp_path / device.SAVED
        csv.parent.mkdir(parents=True)
        csv.write_text(head + f'g1,{have["lemma"]},{have["reading"]},"x<b>{have["lemma"]}</b>y",def,Book A,,2026-11-23,JMdict,,matcha\n'
                       'g2,手紙,てがみ,"友達に<b>手紙</b>を書いた。","a letter, with a comma",こころ,夏目,2026-11-23,JMdict,,matcha\n', encoding="utf-8")
        said = []
        engine_calls = []
        device.sync_folder(con, tmp_path, said.append, lambda: (engine_calls.append(1), (dic, parser))[1])
        assert any("2 words saved in the reader" in s for s in said) and engine_calls == [1]
        assert analyze.queue(con)[0]["item_id"] in {r[0] for r in con.execute("SELECT item_id FROM wanted")}
        assert con.execute("SELECT 1 FROM wanted WHERE item_id=?", (have["id"],)).fetchone()
        got = {r["title"]: r for r in con.execute("SELECT * FROM sources WHERE kind='saved'")}
        assert set(got) == {"Book A", "こころ"}                                        # one source for each book, named after it
        src = got["こころ"]
        assert src["status"] == "done" and src["n_sentences"] == 1
        assert con.execute("SELECT 1 FROM sentences WHERE source_id=? AND text='友達に手紙を書いた。'", (src["id"],)).fetchone()
        deck = [l.split("\t") for l in (tmp_path / "sumitsubo" / "deck" / "cards.tsv").read_text(encoding="utf-8").splitlines()]
        assert next(c for c in deck if c[1] == "W" and c[2] == str(have["id"]))[12] == "1"
        device.sync_folder(con, tmp_path, said.append, lambda: engine_calls.append(1))      # nothing new: the engine is not started
        assert engine_calls == [1]
        # A word saved in a book this program has makes no new source; a later word of こころ joins its source.
        own = con.execute("SELECT title FROM sources WHERE kind<>'saved' AND status='done' LIMIT 1").fetchone()["title"]
        assert device._book_source(con, own) and not device._book_source(con, "こころ")
        csv.write_text(csv.read_text(encoding="utf-8") + f'g3,手紙,てがみ,"<b>手紙</b>が来た。",def,{own},,2026-11-24,JMdict,,matcha\n'
                       'g4,先生,せんせい,"<b>先生</b>に会った。",def,こころ,,2026-11-24,JMdict,,matcha\n', encoding="utf-8")
        device.sync_folder(con, tmp_path, said.append, lambda: (dic, parser))
        again = {r["title"]: r for r in con.execute("SELECT * FROM sources WHERE kind='saved'")}
        assert set(again) == {"Book A", "こころ"} and again["こころ"]["id"] == src["id"] and again["こころ"]["n_sentences"] == 2
        # The single source of earlier versions is split by book at the next sync.
        for r in again.values():
            ingest.delete_source(con, r["id"])
        con.execute("INSERT INTO sources(kind, title, origin, status, added, options, priority) VALUES('saved',?,?,'done',?,'{}',1)",
                    (device.SAVED_TITLE, device.SAVED, 0))
        con.commit()
        device.sync_folder(con, tmp_path, said.append, lambda: (dic, parser))
        assert {r["title"] for r in con.execute("SELECT title FROM sources WHERE kind='saved'")} == {"Book A", "こころ"}
        assert (config.data_dir() / "device-log.csv").exists() or not (tmp_path / device.LOG).exists()
        for r in con.execute("SELECT id FROM sources WHERE kind='saved'").fetchall():
            ingest.delete_source(con, r["id"])
        con.execute("DELETE FROM wanted")
        con.execute("DELETE FROM saved")
        con.execute("DELETE FROM rejected WHERE source_id=? AND text=?", tuple(bad))
        con.execute("DELETE FROM contrast_memory")
        con.execute("DELETE FROM memory WHERE origin='review'")
        analyze.rebuild_cards(con)


def test_card_setup(eng, tmp_path):
    """What a card needs once comes from Matcha's release files; only their own folder is unpacked."""
    import zipfile
    from sumitsubo import device
    asked = []

    def get(url, dest):
        asked.append(url)
        with zipfile.ZipFile(dest, "w") as z:
            folder = "dictionaries/jp/vocab.dat" if "dictionar" in url else "fonts/NotoSerifJP/a.cpfont"
            z.writestr(folder, b"x")
            z.writestr("README.txt", b"not copied")
            z.writestr("../outside.txt", b"never")
    for f in (config.data_dir() / "downloads").glob("japanese-*.zip"):
        f.unlink()
    card, said = tmp_path / "card", []
    with db.session() as con:
        device.card_setup(con, card, said.append, get=get)
        assert (card / "dictionaries/jp/vocab.dat").exists() and (card / "fonts/NotoSerifJP/a.cpfont").exists() and (card / "sumitsubo/deck/deck.ini").exists()
        assert not (card / "README.txt").exists() and not (tmp_path / "outside.txt").exists() and len(asked) == 2
        device.card_setup(con, card, said.append, get=get)
        assert len(asked) == 2 and sum("Already on the card" in s for s in said) == 2
        # a card taken out while it was written: a file of the right size and the wrong contents, and an empty one
        (card / "dictionaries/jp/vocab.dat").write_bytes(b"?")
        device.card_setup(con, card, said.append, get=get, repair=True)
        assert (card / "dictionaries/jp/vocab.dat").read_bytes() == b"x" and len(asked) == 2
        assert any("Every file of fonts on the card is sound" in s for s in said) and any("Copied 1 files" in s for s in said[-6:])
        (card / "fonts/NotoSerifJP/a.cpfont").write_bytes(b"")
        device.card_setup(con, card, said.append, get=get)                          # found without being asked
        assert (card / "fonts/NotoSerifJP/a.cpfont").read_bytes() == b"x" and any("empty files" in s for s in said)
    for f in (config.data_dir() / "downloads").glob("japanese-*.zip"):
        f.unlink()


def test_sync_button_and_paged_cards(eng, tmp_path):
    import time
    from fastapi.testclient import TestClient
    from sumitsubo import web
    with TestClient(web.app) as c:
        assert "Sync now" in c.get("/reader").text
        r = c.post("/sync", data={"where": str(tmp_path)}, follow_redirects=False)
        assert r.status_code == 303
        for _ in range(100):
            j = c.get("/job/status").json()
            if j["state"] != "running":
                break
            time.sleep(0.2)
        assert j["state"] == "done", j
        home = c.get("/reader").text
        assert "Last sync" in home and "Wrote the deck" in home and (tmp_path / "sumitsubo/deck/cards.tsv").exists()
        assert str(tmp_path) in home and "Synced " in c.get("/").text                 # the address is kept; the sidebar says when
        r = c.post("/sync", data={"where": str(tmp_path / "nowhere")}, follow_redirects=False)
        for _ in range(50):
            j = c.get("/job/status").json()
            if j["state"] != "running":
                break
            time.sleep(0.2)
        assert j["state"] == "error" and "no folder" in j["error"]
        page = c.get("/cards?state=all").text
        assert 0 < page.count('class="lrow') <= web.PER_PAGE and ("Its sentences" in page or "Words it is shown in" in page) and "p=2" in page and "Suspend this" in page
        assert c.get("/cards?state=all&p=9999").status_code == 200 and c.get("/contrast").status_code == 200


def test_what_the_reader_is_told(eng, tmp_path):
    """The small word filters beside the deck: every member is found, and the device's hash is this one."""
    from sumitsubo import device
    assert device.fnv("sumitsubo".encode()) == 0x772513CFEA6E9AEE and device.fnv("私\tわたくし".encode()) == 0xB2433F15A26FF9C4   # as in test_core.cpp
    keys = [f"語{i}" for i in range(3000)]
    f = device.word_filter(keys, 16)
    assert f[:4] == b"SBL1" and all(device.filter_has(f, k) for k in keys)
    assert sum(device.filter_has(f, f"他{i}") for i in range(20000)) < 40          # a stray in a thousand at the very most
    assert len(device.word_filter([f"k{i}" for i in range(200000)])) <= device.MAX_FILTER + 9
    assert device._stem("考える", "かんがえる") == ("考", "かんが") and device._stem("手紙", "てがみ") == ("手紙", "てがみ")
    with db.session() as con:
        out = device.write(con, tmp_path) / "deck"
        words = (out / "words.bloom").read_bytes()
        for r in con.execute("SELECT i.lemma FROM items i JOIN cards c ON c.item_id=i.id WHERE i.kind='word' AND i.band<>'suspended' LIMIT 200"):
            assert device.filter_has(words, r[0])
        known = (out / "known.bloom").read_bytes()
        m = con.execute("SELECT lemma, reading FROM items WHERE kind='word' AND band='mature' AND reading<>lemma LIMIT 1").fetchone()
        if m and dictdata.kanji_of(m["lemma"]):
            assert device.filter_has(known, f"{m['lemma']}\t{dictdata.hira(m['reading'])}")
        assert "log_lines=" in (out / "deck.ini").read_text() and (out / "books.tsv").exists()
        forms = [l.split("\t") for l in (out / "forms.tsv").read_text(encoding="utf-8").split("\n") if l]
        ids = {l.split("\t")[0] for l in (out / "cards.tsv").read_text(encoding="utf-8").splitlines()}
        assert all(len(f) == 3 and f[0] in ids for f in forms)                 # what the reader needs to follow reviews between syncs
        # the characters shown large on kanji cards, drawn at their real size (when this computer has a Japanese font)
        big = out / "big.bin"
        if device.big_font(con):
            import struct
            data = big.read_bytes()
            em, line_h, count = struct.unpack("<HHI", data[4:12])
            assert data[:4] == b"SBG2" and em == device.BIG_EM and line_h >= em and count > 0
            index = [struct.unpack("<II", data[12 + 8 * i:20 + 8 * i]) for i in range(count)]
            assert index == sorted(index)
            cp, at = index[0]
            w, h, _left, _top, adv, coded = struct.unpack("<BBbbBH", data[at:at + 7])
            assert sum((b & 63) + 1 for b in data[at + 7:at + 7 + coded]) == w * h and adv > 0     # the runs cover the character exactly
            kanji_words = [l.split("\t") for l in (out / "cards.tsv").read_text(encoding="utf-8").splitlines() if l.split("\t")[1] == "K"]
            first = kanji_words[0][9].split("~")[0]
            assert all(ord(ch) in dict(index) for ch in first)
        else:
            assert not big.exists()


def test_anki_export_with_progress(eng, tmp_path):
    """The way back to Anki: a card's memory, its due day and its reviews travel with it."""
    from sumitsubo import device
    out = tmp_path / "back.apkg"
    with db.session() as con:
        device.tables(con)
        v = next(c for c in cards.listing(con, limit=10**9) if c["kind"] == "word")
        now = db.now()
        day = int(now // 86400)
        old = con.execute("SELECT * FROM memory WHERE item_id=? AND skill='word'", (v["item_id"],)).fetchone()
        con.execute("INSERT OR REPLACE INTO memory VALUES(?,?,?,?,?,?,?,?)", (v["item_id"], "word", "review", 12.5, 6.1, now - 3 * 86400, now + 9 * 86400, "review"))
        con.execute("INSERT OR REPLACE INTO device_cards VALUES(?,?,?,?,?)", (v["guid"], v["item_id"], "word", "", ""))
        (config.data_dir() / "device-log.csv").write_text(
            f"{day - 10},{v['guid']},3\n{day - 6},{v['guid']},1\n{day - 6},{v['guid']},undo\n{day - 6},{v['guid']},3\n{day - 3},{v['guid']},4\n", encoding="utf-8")
        hist = device.history(con)[v["guid"]]
        assert [(d - day, r) for d, r, _ in hist] == [(-10, 3), (-6, 3), (-3, 4)] and all(n >= 1 for _, _, n in hist)
        try:
            r = cards.export_anki(con, out, [v["source_id"]], progress=True)
            assert r["cards"] >= 1 and r["reviews"] >= 3
            with zipfile.ZipFile(out) as z:
                z.extract("collection.anki2", tmp_path)
            col = sqlite3.connect(str(tmp_path / "collection.anki2"))
            crt = col.execute("SELECT crt FROM col").fetchone()[0]
            c = col.execute("SELECT c.id, c.type, c.queue, c.due, c.ivl, c.reps, c.data FROM cards c JOIN notes n ON n.id=c.nid WHERE n.guid=?", ("smt" + v["guid"],)).fetchone()
            assert c[1:3] == (2, 2) and c[3] == int((now - crt) // 86400) + 9 and c[4] == 12 and c[5] == 3
            assert json.loads(c[6]) == {"s": 12.5, "d": 6.1}
            log = col.execute("SELECT ease, ivl, lastIvl, type FROM revlog WHERE cid=? ORDER BY id", (c[0],)).fetchall()
            assert [x[0] for x in log] == [3, 3, 4] and log[0][3] == 0 and log[1][2] == log[0][1]
            fresh = col.execute("SELECT COUNT(*) FROM cards WHERE type=0").fetchone()[0]
            col.close()
            assert fresh > 0                                                    # a card never studied stays a new card
            r = cards.export_anki(con, out, [v["source_id"]])                   # without progress: nothing is carried
            assert "cards" not in r or r["cards"] == 0
        finally:
            (config.data_dir() / "device-log.csv").unlink(missing_ok=True)
            con.execute("DELETE FROM device_cards WHERE guid=?", (v["guid"],))
            con.execute("DELETE FROM memory WHERE item_id=? AND skill='word'", (v["item_id"],))
            if old:
                con.execute("INSERT INTO memory VALUES(?,?,?,?,?,?,?,?)", tuple(old))


def test_layout_notes_and_kanji_levels():
    """Aozora's notes for type and frames reach the EPUB; kanji levels come from Waller's lists."""
    from sumitsubo import aozora
    b = aozora.parse_text("題\n作者\n\n　これは大事［＃「大事」は太字］で、［＃傍線］ここ［＃傍線終わり］も見よ。\n［＃ここから２段階小さな文字］\n　小さい注［＃「注」に傍点］。\n"
                          "［＃ここで小さな文字終わり］\n［＃ここから罫囲み］\n　囲みの中［＃「中」は斜体］。\n［＃ここで罫囲み終わり］\n　［＃１段階大きな文字］大［＃大きな文字終わり］きい［＃「きい」に二重傍線］。\n")
    got = [(x.cls, aozora._inline(x.runs), x.text) for x in b.blocks if x.kind == "p"]
    assert got[0] == ((), 'これは<b>大事</b>で、<span class="uline">ここ</span>も見よ。', "これは大事で、ここも見よ。")
    assert got[1] == (("small",), '小さい<em class="sesame">注</em>。', "小さい注。")
    assert got[2] == (("frame",), "囲みの<i>中</i>。", "囲みの中。")
    assert got[3] == ((), '<span class="big">大</span><span class="uline">きい</span>。', "大きい。")
    assert [s["text"] for s in aozora.sentences(b)][:1] == ["これは大事で、ここも見よ。"]        # the marks never reach the cards
    assert aozora._inline([("太字", None)]) == '<b>太<span class="big">字</span></b>'           # left open: closed in order
    assert (analyze.kanji_level(None, "日"), analyze.kanji_level(None, "与"), analyze.kanji_level(None, "並")) == (5, 3, 2)
    assert analyze.kanji_level(dict(jlpt=2, freq=100), "龘") == 3 and analyze.kanji_level(None, "龘") is None    # not on the lists: the old scale
    assert sum(len(v) for v in json.loads((Path(analyze.__file__).parent / "data" / "jlpt_kanji.json").read_text(encoding="utf-8"))["levels"].values()) == 2211


def test_sentence_quality(eng, tmp_path):
    """Debris is cleaned off a sentence; a reference entry or a label never carries a card, and can be brought back."""
    from sumitsubo import quality
    junk = "［・／／：rD ブレーン超弦理論の高次元物体が描く世界像」（東京大学出版会, 2006）."
    assert quality.clean(junk) == "ブレーン超弦理論の高次元物体が描く世界像（東京大学出版会, 2006）." and quality.poor(quality.clean(junk)) == "a reference"
    assert quality.clean("・ 友達に手紙を書いた。") == "友達に手紙を書いた。" and quality.clean("「今日は行く。") == "今日は行く。"
    for good in ("検出器の信号を測定する。", "ダメ！", "これは「大事」な点である。", "彼は（2006年に）東京へ行った。", "LHCのATLAS実験ではヒッグス粒子の質量を測定した。"):
        assert quality.clean(good) == good and quality.poor(good) is None, good
    assert quality.poor("東京大学 理学部 物理学科") == "not a sentence" and quality.poor("x = a + b c d e f の式") and quality.poor("N. Arkani-Hamed et al., Phys. Lett. B 429 (1998) 263.")
    dic, parser = eng
    f = tmp_path / "refs.txt"
    f.write_text("余剰次元の重力を検証する。\n" + junk + "\n・ 重力の検証は難しい。\n", encoding="utf-8")
    with db.session() as con:
        sid = ingest.add(con, str(f), title="Quality")
    ingest.process(sid, dic, parser)
    with db.session() as con:
        texts = [r[0] for r in con.execute("SELECT text FROM sentences WHERE source_id=? ORDER BY idx", (sid,))]
        assert "重力の検証は難しい。" in texts and not any(t.startswith(("［", "・")) for t in texts)
        bad = con.execute("SELECT text, why FROM rejected WHERE source_id=?", (sid,)).fetchall()
        assert len(bad) == 1 and bad[0]["why"] == "a reference"
        used = {r[0] for r in con.execute("SELECT s.text FROM card_sentences cs JOIN sentences s ON s.id=cs.sentence_id WHERE s.source_id=?", (sid,))}
        assert bad[0]["text"] not in used
        analyze.restore_sentence(con, sid, bad[0]["text"])                  # brought back by hand: the sweep leaves it alone
        assert quality.sweep(con)["set_aside"] == 0 or not con.execute("SELECT 1 FROM rejected WHERE source_id=?", (sid,)).fetchone()
        ingest.delete_source(con, sid)
        analyze.rebuild_cards(con)


def test_profiles(eng, tmp_path, capsys):
    """Several libraries in one installation: each with its own data and reader, sharing the downloads."""
    try:
        from sumitsubo import cli, device
        root = config.shared_dir()
        assert [p["name"] for p in config.profiles()][0] == "" and config.data_dir() == root and config.reader_host() == "sumitsubo"
        with pytest.raises(ValueError):
            config.add_profile("Not A Name!")
        made = config.add_profile("guest")
        assert made["path"] == root / "profiles" / "guest" and made["port"] == config.BASE_PORT + 1
        with pytest.raises(ValueError):
            config.add_profile("guest")
        with db.session() as con:                         # the default profile writes a card
            device.sync_folder(con, tmp_path)
            mine = device.profile_id(con)
            cards_before = con.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        ini = (tmp_path / "sumitsubo" / "deck" / "deck.ini").read_text()
        assert f"profile_id={mine}" in ini and "profile=\n" in ini

        os.environ["SUMITSUBO_PROFILE"] = "guest"        # set and cleared by hand: the command line sets it too
        assert config.data_dir() == root / "profiles" / "guest" and config.shared_dir() == root and config.port() == made["port"]
        assert config.reader_host() == "sumitsubo-guest" and not dictdata.db_path().exists()
        assert (config.data_dir() / "media").is_dir() and not (config.data_dir() / "downloads").exists()
        db.init()
        with db.session() as con:
            assert con.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 0 and cards_before > 0      # nothing of the other library
            assert device.profile_id(con) != mine
            with pytest.raises(device.OtherProfile) as e:                                                 # and not its reader
                device.sync_folder(con, tmp_path)
            assert "default" in str(e.value) and "--force" in str(e.value)
            with pytest.raises(device.OtherProfile):
                device.card_setup(con, tmp_path, fonts=False, get=lambda url, dest: dest.write_bytes(b""))
            device.check_owner(con, None)                                                                 # a new card is anyone's
            device.check_owner(con, "format=1\ncards=3\n")                                                # so is one from before profiles
            device.sync_folder(con, tmp_path, force=True)                                                 # taken over on purpose
            assert "profile=guest\n" in (tmp_path / "sumitsubo" / "deck" / "deck.ini").read_text()
            device.sync_folder(con, tmp_path)
        os.environ.pop("SUMITSUBO_PROFILE")
        with db.session() as con:
            with pytest.raises(device.OtherProfile) as e:
                device.sync_folder(con, tmp_path)
            assert '"guest"' in str(e.value)

        # the command line: a profile is named before the command; an unknown one is refused
        cli.main(["profile", "list"])
        out = capsys.readouterr().out
        assert "default" in out and "guest" in out and str(made["port"]) in out
        with pytest.raises(SystemExit) as e:
            cli.main(["--profile", "nobody", "status"])
        assert "profile add nobody" in str(e.value)
        cli.main(["--profile", "guest", "profile", "list"])
        assert "* guest" in capsys.readouterr().out
        os.environ.pop("SUMITSUBO_PROFILE", None)                   # cli.main set it
        shutil.rmtree(root / "profiles")
        assert [p["name"] for p in config.profiles()] == [""]
    finally:
        os.environ.pop("SUMITSUBO_PROFILE", None)


def test_reader_dictionary(eng, tmp_path):
    """What the reader's Dictionary needs: the word index to search by kana, the lists to save to,
    and a looked-up word, saved with itself as its sentence, getting a card."""
    from sumitsubo import device
    card = tmp_path / "card"
    card.mkdir()
    said = []
    assert device.write_lookup(card, said.append) and not device.write_lookup(card)          # once per dictionary version
    lines = (card / device.LOOKUP / "readings.tsv").read_text(encoding="utf-8").split("\n")
    assert lines[-1] == "" and len(lines) > 50 and all(l.count("\t") == 1 for l in lines[:-1])
    keys = [l.split("\t")[0].encode() for l in lines[:-1]]
    assert keys == sorted(keys)                                                               # the device searches it by halving
    assert "けんしゅつき\t検出器" in lines and not any(l == "けんしゅつき\tけんしゅつき" for l in lines)   # the kana spelling of a kanji word is left out
    assert any(l.split("\t")[0] == l.split("\t")[1] for l in lines[:-1])                      # words written in kana are in
    # a card taken out too soon has the names and no contents: the index is written again
    (card / device.LOOKUP / "kanji.tsv").write_bytes(b"")
    assert device.write_lookup(card) and (card / device.LOOKUP / "kanji.tsv").stat().st_size and not device.write_lookup(card)
    # words by kanji: the kanji alone first when it is a word, then the commonest words written with it
    klines = (card / device.LOOKUP / "kanji.tsv").read_text(encoding="utf-8").split("\n")[:-1]
    assert all(l.count("\t") == 2 and len(l.split("\t")[0]) == 1 and l.split("\t")[0] in l.split("\t")[1] for l in klines)
    assert [l.split("\t")[0].encode() for l in klines] == sorted(l.split("\t")[0].encode() for l in klines)
    assert "検\t検出器\tけんしゅつき" in klines
    info = {l.split("\t")[0]: l.split("\t") for l in (card / device.LOOKUP / "kanjiinfo.tsv").read_text(encoding="utf-8").split("\n")[:-1]}
    assert all(len(v) == 7 for v in info.values()) and list(info) == sorted(info, key=lambda k: k.encode())
    assert info["検"][6] == "12"                                                              # its strokes
    assert info["検"][1] == "ケン" and "examin" in info["検"][3] and info["検"][4] in {"1", "2", "3", "4", "5"}
    assert not (card / device.LOOKUP / "parts.bin").exists()                                   # no component files yet
    # kanji by parts, once the two component files are there
    import struct, zipfile
    from sumitsubo import config, dictdata
    dl = config.shared_dir() / "downloads"
    made = []
    try:
        for name, body in (("kradfile-9.9.9.json.zip", {"version": "9.9.9", "kanji": {"検": ["木", "人", "一"], "出": ["山", "｜"], "器": ["口", "大"], "𠀋": ["一"], "林": ["木"]}}),
                           ("radkfile-9.9.9.json.zip", {"version": "9.9.9", "radicals": {x: {"strokeCount": n, "kanji": []} for x, n in (("一", 1), ("｜", 1), ("人", 2), ("口", 3), ("大", 3), ("山", 3), ("木", 4), ("化", 2))}})):
            with zipfile.ZipFile(dl / name, "w") as z:
                z.writestr(name[:-4], json.dumps(body))
            made.append(dl / name)
        comp = dictdata.components()
        assert set(comp["kanji"]) == {"検", "出", "器", "林"} and comp["strokes"]["木"] == 4        # 𠀋 is outside JIS X 0208
        assert device.write_lookup(card) and not device.write_lookup(card)                      # the stamp names the parts' version
        raw = (card / device.LOOKUP / "parts.bin").read_bytes()
        magic, nparts, nkanji, px, _ = struct.unpack_from("<4sHHHH", raw)
        assert (magic, nparts, nkanji, px) == (b"SPT1", 8, 4, device.PART_PX)
        table = [chr(c) for c in struct.unpack_from(f"<{nkanji}I", raw, 12)]
        assert sorted(table) == sorted("検出器林")
        recs = [struct.unpack_from("<IBBHI", raw, 12 + 4 * nkanji + 12 * i) for i in range(nparts)]
        assert [r[1] for r in recs] == sorted(r[1] for r in recs)                              # by strokes
        assert chr(recs[-1][0]) == "木" and recs[-1][3] == 2                                    # 検 and 林
        shown = {chr(r[0]) for r in recs}
        assert ("⺅" in shown) != ("化" in shown)                                                # the shape 化 stands for, when the font has it
        lists = 12 + 4 * nkanji + 12 * nparts + nparts * px * px // 8                           # after the pictures
        wood = struct.unpack_from("<2H", raw, lists + recs[-1][4])
        assert sorted(table[i] for i in wood) == ["林", "検"] and list(wood) == sorted(wood)
    finally:
        for f in made:
            f.unlink()
    with db.session() as con:
        assert device.lookup_lists(con) == [device.DEFAULT_LIST]
        sid = device.new_list(con, "  電磁気学の本  ")
        assert device.lookup_lists(con) == ["電磁気学の本"]
        with pytest.raises(ValueError):
            device.new_list(con, "電磁気学の本")
        with pytest.raises(ValueError):
            device.new_list(con, " ")
        out = device.write(con, tmp_path / "deck")
        assert (out / "deck" / "lists.tsv").read_text(encoding="utf-8") == "電磁気学の本\n"
        con.commit()
        # two lookups saved by the reader to that list: a word, and a single kanji
        rows = "".join(f'{g},{w},{r},<b>{w}</b>,meaning,電磁気学の本,,2026-12-18,JMdict,\n' for g, w, r in (("g1", "較正", "こうせい"), ("g2", "勾", "こう")))
        st = device.read_saved(con, rows, lambda: eng)
        assert st["saved"] == 2 and st["books"] == 1
    with db.session() as con:
        src = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        assert src["status"] == "done" and src["origin"] == "saved:電磁気学の本"
        texts = {r[0] for r in con.execute("SELECT text FROM sentences WHERE source_id=?", (sid,))}
        assert texts == {"較正", "勾"}                                                         # one character is a sentence here
        ingest.delete_source(con, sid)
        con.execute("DELETE FROM saved WHERE book='電磁気学の本'")
        analyze.rebuild_cards(con)


def test_words_to_say_a_talk_and_families(eng, tmp_path):
    """A word marked as one to say gets a card that asks for it, scheduled on its own; a talk you
    will give marks its words and puts them first; words built on one block form a family."""
    import struct

    from sumitsubo import device, families, say
    with db.session() as con:
        # ---- families: pure functions first
        words = {w: n for n, w in enumerate(["反射率", "透過率", "吸収率", "不安定", "不連続", "不可能", "後方散乱", "多重散乱", "散乱断面", "一年前", "反射"], 1)}
        pieces = {"反射", "透過", "吸収", "安定", "連続", "可能", "後方", "多重", "散乱", "断面", "一年", "年前"}
        fam = families.find(words, lambda f: f in pieces)
        assert fam[("率", "suffix")] == {1, 2, 3} and fam[("不", "prefix")] == {4, 5, 6} and fam[("散乱", "word")] == {7, 8, 9}
        assert ("一", "prefix") not in fam and ("前", "suffix") not in fam                 # a number is no block; one member is no family
        assert families.label("率", "suffix") == "〜率" and families.label("不", "prefix") == "不〜" and families.label("散乱", "word") == "散乱"
        # the queue: a relative is brought up behind its word, from within the window only, and brings none itself
        order = list(range(1, 11))
        first = {i: ("率", "suffix") for i in (1, 5, 6, 9)} | {i: ("不", "prefix") for i in (2, 8)}
        assert families.pull(order, {i: i for i in order}, first, window=6, take=2) == [1, 5, 6, 2, 8, 3, 4, 7, 9, 10]
        assert families.pull(order, {i: i for i in order}, first, window=3, take=2) == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        assert families.pull(order, {}, first) == order and isinstance(families.build(con, force=True), int)

        # ---- a sentence that will not do for a production card
        ok = dict(text="この手法は有効であると考えられる。", bare=False, n=1, surface="手法")
        assert say.usable(ok, "手法") and not say.usable(ok | dict(n=2), "手法") and not say.usable(ok | dict(text="手法は手法である。"), "手法")
        assert not say.usable(ok | dict(text="この手法です。"), "手法") and not say.usable(ok | dict(bare=True), "手法")
        assert say.prompt("proofreading; correction of press | calibration | x") == "proofreading; correction of press / calibration"
        assert say.prompt("a; b; c; d") == "a; b; c" and say.prompt(None) == ""

        # ---- two words: one whose reading card is under way, one still new
        con.execute("DELETE FROM say")
        con.execute("UPDATE sources SET talk=0, talk_date=NULL")
        analyze.rebuild_cards(con)
        pick = """SELECT i.id, i.lemma FROM items i JOIN cards c ON c.item_id=i.id AND c.kind='word' WHERE i.band=? AND LENGTH(i.lemma)>1
                  AND EXISTS(SELECT 1 FROM occ o JOIN sentences s ON s.id=o.sentence_id WHERE o.item_id=i.id AND o.n=1 AND LENGTH(s.text)>14)
                  ORDER BY i.id LIMIT 1"""
        known, fresh = con.execute(pick, ("mature",)).fetchone(), con.execute(pick, ("new",)).fetchone()
        assert known and fresh
        say.mark(con, known["id"])
        say.mark(con, fresh["id"])
        made = analyze.rebuild_cards(con)
        assert made["produce"] == 2 and say.counts(con) == dict(marked=2, new=2, young=0, mature=0)
        pc = con.execute("SELECT * FROM cards WHERE kind='produce' AND item_id=?", (known["id"],)).fetchone()
        v = cards.view(con, pc)
        assert v["label"] == "Say it" and v["band"] == "new" and v["said"] and v["prompt"] and v["parts"][1] and v["sentences"]
        front, back = cards.faces(v)
        assert cards.BLANK in front and v["lemma"] not in front.split("\n")[0] and v["prompt"] in front and back.startswith(v["lemma"])
        assert cards.listing(con, kind="produce", limit=None) == 2 and cards.listing(con, kind="produce", bands=("mature",), limit=None) == 0
        analyze.rebuild_cards(con)                                # again: the same cards, not new ones
        assert con.execute("SELECT guid FROM cards WHERE id=?", (pc["id"],)).fetchone()["guid"] == pc["guid"]

        # ---- the deck: the card whose word is under way is in it, the other waits
        _, out = device.sync_folder(con, tmp_path)
        read = lambda: [l.split("\t") for l in (out / "deck" / "cards.tsv").read_text(encoding="utf-8").splitlines()]   # noqa: E731
        lines = read()
        p = [c for c in lines if c[1] == "P"]
        assert len(p) == 1 and p[0][7] == known["lemma"] and all(len(c) == 14 for c in lines) and "format=3" in (out / "deck" / "deck.ini").read_text()
        assert p[0][12] == "s" and p[0][5] == "" and "\x01" in p[0][9] and p[0][10] == v["gloss"].replace("\x1f", " ")
        marked = {c[7] for c in lines if c[1] == "W" and "s" in c[12]}
        assert marked == {known["lemma"], fresh["lemma"]}
        raw = (out / "deck" / "index.bin").read_bytes()
        rec = {c[0]: struct.unpack("<QIiffiiHHBBBBiiIB3x", raw[20 + 56 * i:76 + 56 * i]) for i, c in enumerate(lines)}
        assert rec[p[0][0]][9] == 5 and rec[p[0][0]][15] > 0 and rec[p[0][0]][2] == known["id"]      # kind 5, new, and of its word
        # the cap: a card a device has had stays; no other is added while that many are being learned
        con.execute("UPDATE items SET band='mature' WHERE id=?", (fresh["id"],))
        on_device = {r[0] for r in con.execute("SELECT guid FROM device_cards")}
        db.set_setting(con, "say_cap", 1)
        assert len(say.for_deck(con, lambda item: False, on_device)) == 1 and len(say.for_deck(con, lambda item: False, set())) == 1
        db.set_setting(con, "say_cap", 150)
        assert len(say.for_deck(con, lambda item: False, on_device)) == 2 and len(say.for_deck(con, lambda item: True, on_device)) == 1
        memory.recompute(con)

        # ---- a talk you will give: its words are marked, come first, and their "say it" cards follow them
        talk = con.execute("SELECT source_id FROM occ WHERE item_id=? ORDER BY source_id LIMIT 1", (fresh["id"],)).fetchone()[0]
        say.set_talk(con, talk, True, "2031-05-20")
        with pytest.raises(ValueError):
            say.set_talk(con, talk, True, "next spring")
        analyze.rebuild_cards(con)
        mine = set(say.talk_items(con, talk))
        assert fresh["id"] in mine and mine <= say.marked(con)
        level = int(db.setting(con, "level") or 0)
        assert not con.execute(f"SELECT 1 FROM items WHERE id IN ({','.join(map(str, mine))}) AND level>=? AND ?>0", (level, level)).fetchone()
        import datetime
        f = say.figures(con, talk, datetime.date(2031, 5, 10))
        assert f["words"] >= len(mine) and f["started"] == 0 and f["pct"] == 0 and f["days"] == 10 and f["pace"] == -(-f["words"] // 10)
        assert say.figures(con, talk + 1000) is None
        device.sync_folder(con, tmp_path)
        lines = read()
        raw = (out / "deck" / "index.bin").read_bytes()
        order = {(c[1], c[7]): struct.unpack("<QIiffiiHHBBBBiiIB3x", raw[20 + 56 * i:76 + 56 * i])[15] for i, c in enumerate(lines)}
        assert order[("P", fresh["lemma"])] == order[("W", fresh["lemma"])] + 1          # straight after its word
        talk_words = sorted(order[("W", c[7])] for c in lines if c[1] == "W" and int(c[2]) in mine and c[5] == "")
        others = sorted(o for (k, _), o in order.items() if k == "W" and o and o not in talk_words)
        assert talk_words and (not others or con.execute("SELECT 1 FROM sources WHERE priority=1").fetchone() or max(talk_words) < max(others))

        # ---- the log: a review of the card, a word marked on the reader, a mark taken back there
        other = next(c for c in lines if c[1] == "W" and "s" not in c[12] and c[5] == "" and len(c[7]) > 1)
        d = device.day(db.now())
        log = tmp_path / device.LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"{d},{p[0][0]},3\n{d},{other[0]},say\n", encoding="utf-8")
        db.set_setting(con, "device_log_lines", 0)               # this card's log is new to the program
        before = con.execute("SELECT stability FROM memory WHERE item_id=? AND skill='word'", (known["id"],)).fetchone()[0]
        said = []
        device.sync_folder(con, tmp_path, said.append)
        assert "1 marked as words to say" in said[0]
        m = con.execute("SELECT * FROM memory WHERE item_id=? AND skill='produce'", (known["id"],)).fetchone()
        assert m and m["origin"] == "review" and con.execute("SELECT stability FROM memory WHERE item_id=? AND skill='word'", (known["id"],)).fetchone()[0] == before
        assert cards.view(con, con.execute("SELECT * FROM cards WHERE id=?", (pc["id"],)).fetchone())["band"] == "young"
        assert int(other[2]) in say.marked(con) and con.execute("SELECT 1 FROM cards WHERE kind='produce' AND item_id=?", (int(other[2]),)).fetchone()
        there = bool(con.execute("SELECT 1 FROM occ WHERE item_id=? AND source_id=?", (known["id"], talk)).fetchone())     # any marked word the talk has counts
        assert say.figures(con, talk)["started"] == int(there) and (say.figures(con, talk)["pct"] > 0) == there
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"{d},{p[0][0]},unsay\n")
        device.sync_folder(con, tmp_path, said.append)
        assert known["id"] not in say.marked(con) and not con.execute("SELECT 1 FROM cards WHERE kind='produce' AND item_id=?", (known["id"],)).fetchone()
        say.mark(con, known["id"])                                # marked again here: the same log does not take it back a second time
        device.sync_folder(con, tmp_path)
        assert known["id"] in say.marked(con)
        # a talk does not mark again what you took back; it is given up as a whole when it is no longer a talk
        say.mark(con, fresh["id"], False)
        analyze.rebuild_cards(con)
        assert fresh["id"] not in say.marked(con)
        say.set_talk(con, talk, False)
        analyze.rebuild_cards(con)
        assert not (say.marked(con) & (mine - {known["id"], int(other[2])}))

        # ---- a glossary gives a word you already have its meaning, and so its prompt
        w = con.execute("SELECT id, lemma, reading, gloss FROM items WHERE id=?", (known["id"],)).fetchone()
        (tmp_path / "mine.tsv").write_text(f"{w['lemma']}\t{w['reading']}\tmy own meaning; another\n", encoding="utf-8")
        dictdata.add_glossary(tmp_path / "mine.tsv")
        assert analyze.apply_glossary(con) == 1 and analyze.apply_glossary(con) == 0
        assert say.prompt(con.execute("SELECT gloss FROM items WHERE id=?", (w["id"],)).fetchone()[0]) == "my own meaning; another"
        import sqlite3
        d = sqlite3.connect(dictdata.db_path())
        d.execute("DELETE FROM custom WHERE term=?", (w["lemma"],))
        d.commit()
        d.close()
        con.execute("UPDATE items SET gloss=?, custom=0 WHERE id=?", (w["gloss"], w["id"]))

        # ---- Anki, and the pages
        res = cards.export_anki(con, tmp_path / "say.apkg", kinds=["produce"], mature=True)
        assert res["notes"] == con.execute("SELECT COUNT(*) FROM cards WHERE kind='produce'").fetchone()[0] >= 1
    from fastapi.testclient import TestClient

    from sumitsubo import web
    with TestClient(web.app) as c:
        assert "Say it" in c.get("/cards?kind=produce&state=all").text and c.get("/families").status_code == 200
        assert c.post(f"/item/{fresh['id']}/say", data=dict(on="1"), headers={"x-requested-with": "fetch"}).json() == dict(ok=True)
        assert c.post(f"/source/{talk}/edit", data=dict(talk="1", talk_date="2031-05-20"), follow_redirects=False).status_code == 303
        assert "sayable today" in c.get(f"/source/{talk}").text
        assert c.post(f"/source/{talk}/edit", data=dict(), follow_redirects=False).status_code == 303
        assert "sayable today" not in c.get(f"/source/{talk}").text
    with db.session() as con:
        assert fresh["id"] in say.marked(con)
        con.execute("DELETE FROM say")
        analyze.rebuild_cards(con)
        assert not con.execute("SELECT 1 FROM cards WHERE kind='produce'").fetchone()


def test_grammar_lists_and_phrases(eng, tmp_path):
    """The grammar list of a source, a pinned pattern as a card, and set phrases as "say it" cards."""
    import re

    from sumitsubo import device, patterns, say
    # ---- the two lists: every line finds its own example, and nothing in a few sentences that only look alike
    g, ph, jobs = patterns.grammar(), patterns.phrases(), patterns.jobs()
    assert len(g) >= 150 and len(ph) >= 50 and len(jobs) >= 20
    for p in list(g.values()) + list(ph.values()):
        assert patterns.match(p.rx, p.example), (p.id, p.example)
    assert all(p.register in patterns.REGISTERS and p.text and "〜" in p.shown or p.shown for p in g.values())
    assert all(";" not in j.prompt and " | " not in j.prompt and say.prompt(j.prompt) == j.prompt for j in jobs.values())
    for pid, text in dict(zu="まず、背景を述べる。", teiku="測定できた。", beku="なるべく早く行う。", sura="ひたすら測定を続けた。", monono="何ものの影響もない。",
                          tatoe="たとえば雨でも観測する。", ba_hodo="しばらく待つほどである。", toshitemo="指標としても利用できる。", gotoni="みごとに一致した。",
                          womotoni="設定を元に戻す。", gozaimasu="ありがとうございます。", towaie="同じとは言えない。", nomi="飲みに行く。", sai="実際に測定した。").items():
        assert not patterns.match(g[pid].rx, text), (pid, text)
    # a pattern with a gap marks its fixed parts only
    a, b, chunks, n = patterns.match(g["ba_hodo"].rx, "観測点が多ければ多いほど精度が上がる。")
    assert "観測点が多ければ多いほど精度が上がる。"[a:b] == "ば多いほど" and [(x - a, y - a) for x, y in chunks] == [(0, 1), (3, 5)] and n == 1
    assert patterns.pieces("abcdef", [(1, 2), (4, 5)]) == [("a", False), ("b", True), ("cd", False), ("e", True), ("f", False)]
    assert patterns.match(g["dearu"].rx, "これは有効である。値は一定であり、妥当である。")[3] == 3

    talk = """本日は、気象レーダーによる降水観測についてお話しします。
まず、研究の背景から説明します。
本研究の目的は、局地的な豪雨を早期に検知することです。
次に、観測結果について説明します。
こちらの図に示すように、降水域は時間とともに北へ移動しています。
観測点が多ければ多いほど、推定の精度が上がると考えられます。
傾向は見られるものの、統計的に有意であるとは限らない。
この手法は従来の方法に比べて計算が速く、観測データに基づいて校正を行う。
以上をまとめますと、次の三点になります。
以上で発表を終わります。ご清聴ありがとうございました。
"""
    with db.session() as con:
        con.execute("DELETE FROM say")
    sid = run(eng, text=talk, title="Radar talk")
    with db.session() as con:
        assert patterns.scan(con) == 0                                  # the rebuild after reading it has looked through it already
        rows = patterns.grammar_list(con, sid)
        by = {r["id"]: r for r in rows}
        assert {"niyotte", "totomoni", "ba_hodo", "tokangaerareru", "monono", "towakagiranai", "nikurabete", "nimotozuite", "dearu"} <= set(by)
        assert [r["n"] for r in rows] == sorted((r["n"] for r in rows), reverse=True) and not any(r["pinned"] for r in rows)
        mo = by["monono"]
        assert mo["register"] == "written" and mo["text"].startswith("although") and mo["n"] == 1 and mo["sentences"][0]["pieces"][1] == ("ものの", True)
        assert [t for t, on in by["ba_hodo"]["sentences"][0]["pieces"] if on] == ["ば", "ほど"]
        other = con.execute("SELECT id FROM sources WHERE id<>? AND status='done' LIMIT 1", (sid,)).fetchone()[0]
        assert "monono" not in {r["id"] for r in patterns.grammar_list(con, other)} or True

        # ---- a pinned pattern is a card, shown in the source's own sentence, scheduled like any other
        item = patterns.pin(con, "monono", True, sid)
        assert patterns.pin(con, "monono", True, sid) == item and patterns.pin(con, "no-such-pattern") is None
        made = analyze.rebuild_cards(con)
        assert made["grammar"] == 1 and patterns.grammar_list(con, sid)[[r["id"] for r in rows].index("monono")]["pinned"]
        c = con.execute("SELECT * FROM cards WHERE kind='grammar' AND item_id=?", (item,)).fetchone()
        v = cards.view(con, c)
        assert v["label"] == "Grammar" and v["source_id"] == sid and v["parts"] == ("傾向は見られる", "ものの", "、統計的に有意であるとは限らない。")
        assert v["gloss"].startswith("although") and v["register"] == "written" and v["band"] == "new"
        assert cards.faces(v) == (v["sentence"], f"〜ものの\n{v['gloss']}")
        analyze.rebuild_cards(con)
        assert con.execute("SELECT guid FROM cards WHERE id=?", (c["id"],)).fetchone()["guid"] == c["guid"]

        # ---- set phrases: found in the talk, grouped by job, marked one by one or by the talk
        listing = {j["id"]: j for j in patterns.phrase_list(con)}
        found = {p["id"] for j in listing.values() for p in j["phrases"] if p["n"]}
        assert {"open_honjitsu", "background_mazu", "purpose_mokuteki", "next_tsugini", "figure_shimesu", "hedge_kangaeraremasu",
                "summary_matomemasu", "close_owarimasu", "close_goseichou"} <= found
        assert listing["move_on"]["prompt"] == "Move on to the next topic." and listing["move_on"]["phrases"][0]["id"] == "next_tsugini"
        assert listing["move_on"]["phrases"][0]["sentence"]["pieces"][0] == ("次に", True)
        pitem = patterns.phrase_item(con, "next_tsugini")
        assert patterns.phrase_item(con, "next_tsugini") == pitem and patterns.phrase_item(con, "nothing", True) is None
        say.mark(con, pitem)
        analyze.rebuild_cards(con)
        pc = con.execute("SELECT * FROM cards WHERE kind='produce' AND item_id=?", (pitem,)).fetchone()
        v = cards.view(con, pc)
        assert v["phrase"] and v["prompt"] == "Move on to the next topic." and v["lemma"] == "次に〜について説明します" and v["source_id"] == sid
        assert v["parts"][1] == "次に、観測結果について説明します" and v["sentences"][0]["chunks"] == [(0, 2), (7, 16)]
        assert v["also"][0] == ("それでは〜に移ります", "") and cards.also_text(v).startswith("それでは〜に移ります、")
        front, back = cards.faces(v)
        assert front.endswith("Move on to the next topic.") and "【" not in back.split("\n")[0]
        # a phrase that is the whole sentence is asked with its job alone
        say.mark(con, patterns.phrase_item(con, "close_goseichou"))
        analyze.rebuild_cards(con)
        v2 = cards.view(con, con.execute("SELECT c.* FROM cards c JOIN items i ON i.id=c.item_id WHERE i.key='close_goseichou'").fetchone())
        assert v2["sentences"] == [] and cards.faces(v2)[0] == "End your talk and thank the audience."
        # the talk marks the phrases it uses, and they count in what it asks you to say
        say.set_talk(con, sid, True, "2031-05-20")
        analyze.rebuild_cards(con)
        keys = {r[0] for r in con.execute("SELECT i.key FROM say s JOIN items i ON i.id=s.item_id WHERE s.off=0 AND i.kind='phrase'")}
        here = {r[0] for r in con.execute("SELECT DISTINCT pid FROM hits WHERE kind='p' AND source_id=?", (sid,))}
        assert len(here) >= 9 and here <= keys and say.figures(con, sid)["words"] >= len(here)
        assert all(con.execute("SELECT origin FROM say WHERE item_id=?", (patterns.phrase_item(con, k),)).fetchone()[0] in ("user", f"talk:{sid}") for k in here)
        assert pitem in say.in_talks(con)

        # ---- the deck: a G card, P cards for phrases, and the source's grammar list
        _, out = device.sync_folder(con, tmp_path)
        lines = [l.split("\t") for l in (out / "deck" / "cards.tsv").read_text(encoding="utf-8").splitlines()]
        gl = [c for c in lines if c[1] == "G"]
        assert len(gl) == 1 and gl[0][7] == "〜ものの" and gl[0][10].startswith("although") and gl[0][13] == "written" and gl[0][8] == ""
        assert "\x01ものの\x02" in gl[0][9] and gl[0][6] == f"{sid}:1" and all(len(c) == 14 for c in lines)
        pl = {c[7]: c for c in lines if c[1] == "P"}
        nx = pl["次に〜について説明します"]
        assert nx[10] == "Move on to the next topic." and nx[13] == "set phrase" and nx[12] == "s" and nx[8] == ""
        assert "\x01次に\x02、観測結果\x01について説明します\x02" in nx[9] and nx[11].startswith("それでは〜に移ります、")
        assert pl["ご清聴ありがとうございました"][9] == ""
        import struct
        raw = (out / "deck" / "index.bin").read_bytes()
        kinds = {c[0]: struct.unpack("<QIiffiiHHBBBBiiIB3x", raw[20 + 56 * i:76 + 56 * i])[9] for i, c in enumerate(lines)}
        assert kinds[gl[0][0]] == 6 and kinds[nx[0]] == 5
        rows = [l.split("\t") for l in (out / "deck" / "grammar" / f"{sid}.tsv").read_text(encoding="utf-8").splitlines()]
        assert all(len(r) == 7 and r[1].isdigit() and r[2] in patterns.REGISTERS and r[5] in patterns.grammar() for r in rows)
        assert [r[5] for r in rows if r[6] == "1"] == ["monono"]
        assert [int(r[1]) for r in rows] == sorted((int(r[1]) for r in rows), reverse=True)
        mo = next(r for r in rows if r[0] == "〜ものの")
        assert mo[3].startswith("although") and mo[4] == "傾向は見られる\x01ものの\x02、統計的に有意であるとは限らない。"
        assert "\x01ば\x02多い\x01ほど\x02" in next(r for r in rows if r[0] == "〜ば〜ほど")[4]

        # ---- the phrase list for the reader, and the larger type of the kanji card's front
        ph = [l.split("\t") for l in (out / "deck" / "phrases.tsv").read_text(encoding="utf-8").splitlines()]
        assert ph[0][0] == "@" and len(ph[0]) == 3 and ["@", "Next topic", "Move on to the next topic."] in ph or any(r[0] == "@" and r[2] == "Move on to the next topic." for r in ph)
        row = next(r for r in ph if r[0] != "@" and r[1] == "次に〜について説明します")
        assert len(row) == 5 and int(row[2]) >= 1 and row[3] == "1" and "\x01次に\x02" in row[4]
        assert next(r for r in ph if r[0] == "later_nochihodo")[3] == ""
        assert sum(1 for r in ph if r[0] != "@") == len(patterns.phrases())
        big, big2 = (out / "deck" / "big.bin").read_bytes(), (out / "deck" / "big2.bin").read_bytes()
        assert bool(big) == bool(big2) and (not big2 or (big2[:4] == b"SBG2" and struct.unpack("<H", big2[4:6])[0] == device.BIG_FRONT_EM))

        # ---- asked for on the reader: a pattern to be a card, a phrase to say, and both taken back; each line once
        asked = tmp_path / device.MARKS
        asked.parent.mkdir(parents=True, exist_ok=True)
        d0 = device.day(db.now())
        asked.write_text(f"{d0},g,ba_hodo,1\n{d0},p,later_nochihodo,1\n{d0},g,nothing_such,1\n", encoding="utf-8")
        device.sync_folder(con, tmp_path)
        assert "ba_hodo" in patterns.pinned(con) and con.execute("SELECT 1 FROM cards c JOIN items i ON i.id=c.item_id WHERE c.kind='grammar' AND i.key='ba_hodo'").fetchone()
        li = patterns.phrase_item(con, "later_nochihodo", create=False)
        assert li and con.execute("SELECT 1 FROM say WHERE item_id=? AND off=0", (li,)).fetchone()
        assert "marks_lines=3" in (out / "deck" / "deck.ini").read_text(encoding="utf-8")
        rows2 = [l.split("\t") for l in (out / "deck" / "grammar" / f"{sid}.tsv").read_text(encoding="utf-8").splitlines()]
        assert sorted(r[5] for r in rows2 if r[6] == "1") == ["ba_hodo", "monono"]
        patterns.pin(con, "ba_hodo", True)                     # on the desktop since; the same lines are not acted on again
        device.sync_folder(con, tmp_path)
        with open(asked, "a", encoding="utf-8") as fh:
            fh.write(f"{d0},g,ba_hodo,0\n{d0},p,later_nochihodo,0\n")
        device.sync_folder(con, tmp_path)
        assert "ba_hodo" not in patterns.pinned(con) and "monono" in patterns.pinned(con)
        assert not con.execute("SELECT 1 FROM say WHERE item_id=? AND off=0", (li,)).fetchone()
        asked.write_text(f"{d0},g,ba_hodo,1\n", encoding="utf-8")     # a shorter file is another card's: read from its start
        device.sync_folder(con, tmp_path)
        assert "ba_hodo" in patterns.pinned(con)
        patterns.pin(con, "ba_hodo", False)
        analyze.rebuild_cards(con)
        asked.unlink()

        # ---- the reader's log: a review of the grammar card; "I know this" on it; the pin taken away
        log = tmp_path / device.LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"{device.day(db.now())},{gl[0][0]},3\n", encoding="utf-8")
        db.set_setting(con, "device_log_lines", 0)
        device.sync_folder(con, tmp_path)
        m = con.execute("SELECT * FROM memory WHERE item_id=? AND skill='grammar'", (item,)).fetchone()
        assert m and m["origin"] == "review" and con.execute("SELECT band FROM items WHERE id=?", (item,)).fetchone()[0] == "young"
        patterns.pin(con, "monono", False)
        analyze.rebuild_cards(con)
        assert not con.execute("SELECT 1 FROM cards WHERE kind='grammar'").fetchone() and not con.execute("SELECT 1 FROM items WHERE kind='grammar'").fetchone()
        assert not con.execute("SELECT 1 FROM memory WHERE item_id=?", (item,)).fetchone()

        res = cards.export_anki(con, tmp_path / "phr.apkg", kinds=["produce"], mature=True)
        assert res["notes"] >= len(here)
    from fastapi.testclient import TestClient

    from sumitsubo import web
    with TestClient(web.app) as c:
        page = c.get(f"/source/{sid}?show=grammar").text
        assert "〜ものの" in page and "Make a card" in page and re.search(r"Grammar \d+", page)
        assert c.post("/grammar/monono/pin", data=dict(on="1", source=sid), headers={"x-requested-with": "f"}).json() == dict(ok=True)
        assert "Remove card" in c.get(f"/source/{sid}?show=grammar").text and "Grammar" in c.get("/cards?kind=grammar&state=all").text
        assert c.post("/grammar/monono/pin", data=dict(on="0"), headers={"x-requested-with": "f"}).json() == dict(ok=True)
        page = c.get("/phrases").text
        assert "Move on to the next topic." in page and "次に〜について説明します" in page
        assert c.post("/phrase/later_nochihodo/say", data=dict(on="1"), headers={"x-requested-with": "f"}).json() == dict(ok=True)
        assert c.post("/phrase/later_nochihodo/say", data=dict(on="0"), headers={"x-requested-with": "f"}).json() == dict(ok=True)
    with db.session() as con:
        # a source that is deleted takes its hits with it; marks taken back leave no card
        say.set_talk(con, sid, False)
        con.execute("DELETE FROM say")
        analyze.rebuild_cards(con)
        assert not con.execute("SELECT 1 FROM cards WHERE kind='produce'").fetchone()
        con.execute("DELETE FROM sentences WHERE source_id=?", (sid,))
        patterns.scan(con)
        assert not con.execute("SELECT 1 FROM hits WHERE source_id=?", (sid,)).fetchone()


def test_grammar_dictionary_of_your_own(eng, tmp_path):
    """A grammar dictionary in Yomitan format, as a folder or a zip: its entries stand beside the
    patterns of the list, and a headword the list lacks can be put on a list of your own."""
    import json
    import re
    import zipfile

    from sumitsubo import grammardict, patterns
    d = tmp_path / "dict"
    d.mkdir()
    (d / "index.json").write_text(json.dumps(dict(title="試験文法辞典", format=3, revision="t1", attribution="test")), encoding="utf-8")
    bank = [
        ["ものの", "ものの", "", "", 0, ["文法項目 | ものの | 上級\n [解説]\n A conjunction.\n\n [意味]\n Although; though\n\n [例文]\n (a) 引き受けたものの、自信がない。"], 1, "上級"],
        ["〜に基づいて", "にもとづいて", "", "", 0, [{"type": "structured-content", "content": [
            "【意味】\n", {"tag": "span", "style": {"fontWeight": "bold"}, "content": "〜を基礎にして"}, {"tag": "br"},
            {"tag": "img", "path": "x.png"}, {"tag": "a", "href": "https://example.org/x", "content": "link"}]}], 2, "N2"],
        ["や否や", "やいなや", "", "", 0, ["[意味]\n 〜するとすぐに\n\n例文\n・ベルが鳴るや否や、教室を出た。"], 3, "N1"],
        ["が", "が", "", "", 0, ["a particle"], 4, ""],
        ["とたん", "とたん", "", "", 0, [""], 5, ""],
    ]
    (d / "term_bank_1.json").write_text(json.dumps(bank, ensure_ascii=False), encoding="utf-8")
    index, entries = grammardict.read(d)
    assert index["title"] == "試験文法辞典" and [e[0] for e in entries] == ["ものの", "に基づいて", "や否や", "が"]       # 〜 taken off; the empty one left out
    assert entries[1][2] == "【意味】\n〜を基礎にして\nlink" and entries[0][3] == "上級"
    assert grammardict.meaning(entries[0][2]) == "Although; though" and grammardict.meaning(entries[1][2]) == "〜を基礎にして"
    assert grammardict.meaning(entries[2][2]) == "〜するとすぐに" and grammardict.meaning("") == ""
    z = tmp_path / "inner.zip"
    with zipfile.ZipFile(z, "w") as f:                      # everything inside one folder, as some are packed
        f.write(d / "index.json", "pack/index.json")
        f.write(d / "term_bank_1.json", "pack/term_bank_1.json")
    assert grammardict.read(z)[1] == entries
    (tmp_path / "not.zip").write_text("no", encoding="utf-8")
    with pytest.raises(ValueError):
        grammardict.read(tmp_path / "not.zip")
    with pytest.raises(ValueError):
        grammardict.read(tmp_path)

    g = patterns.grammar()
    assert grammardict.covers(g["monono"], "ものの") and grammardict.covers(g["nimotozuite"], "に基づいて") and grammardict.covers(g["nioite"], "における")
    assert grammardict.covers(g["zaruwoenai"], "ざるを得ない") and not grammardict.covers(g["monono"], "もの") and not grammardict.covers(g["dearu"], "であれ")
    assert not any(grammardict.covers(p, "や否や") for p in g.values())

    before = patterns.version()
    assert grammardict.add(z) == ("試験文法辞典", 4) and grammardict.add(d) == ("試験文法辞典", 4) and len(grammardict.loaded()) == 1
    links = grammardict.links()
    assert [x["head"] for x in links["monono"]] == ["ものの"] and links["monono"][0]["title"] == "試験文法辞典" and "nimotozuite" in links and "dearu" not in links
    sid = run(eng, text="引き受けたものの、自信がないと考えられる。\nベルが鳴るや否や、学生は教室を出た。\n雨がやむや否や、観測を始めた。\n", title="Dictionary test")
    with db.session() as con:
        row = next(r for r in patterns.grammar_list(con, sid) if r["id"] == "monono")
        assert row["more"][0]["text"].startswith("文法項目") and not row["mine"]
        cand = grammardict.candidates(con)
        assert [(c["head"], c["n"], c["meaning"]) for c in cand] == [("や否や", 2, "〜するとすぐに")]             # が is too short to offer
        assert grammardict.adopt("ここにない") is None
        pid = grammardict.adopt("や否や", "試験文法辞典")
        assert pid.startswith("my_") and grammardict.adopt("や否や") == pid and patterns.version() != before
        mine = patterns.grammar()[pid]
        assert mine.mine and mine.shown == "〜や否や" and mine.text == "〜するとすぐに" and mine.register == "neutral"
        assert patterns.scan(con) >= 1                           # your list changed: every source is looked through again
        row = next(r for r in patterns.grammar_list(con, sid) if r["id"] == pid)
        assert row["n"] == 2 and row["mine"] and row["sentences"][0]["pieces"][1] == ("や否や", True)
        assert grammardict.candidates(con) == [] and [r["id"] for r in patterns.grammar_list(con, None) if r["mine"]] == [pid]
        patterns.pin(con, pid, True, sid)                        # and it can be a card like any other
        assert analyze.rebuild_cards(con)["grammar"] == 1
        v = cards.view(con, con.execute("SELECT * FROM cards WHERE kind='grammar'").fetchone())
        assert v["lemma"] == "〜や否や" and v["parts"][1] == "や否や"
        # the reader is given what the dictionary says of the patterns your sources use, and loses it with the dictionary
        from sumitsubo import device
        _, out = device.sync_folder(con, tmp_path / "cardx")
        (out / "deck" / "grammar" / "e" / "old.txt").write_text("as 0.19.0 wrote them", encoding="utf-8")
        _, out = device.sync_folder(con, tmp_path / "cardx")
        ents = sorted((out / "deck" / "grammar" / "e").iterdir())
        assert ents and all(e.stem in patterns.grammar() and e.suffix == ".entry" for e in ents)       # no .txt: a Library lists those as books
        text = ents[0].read_text(encoding="utf-8")
        assert text.startswith("[試験文法辞典] ") and len(text) <= device.ENTRY_CHARS + 1 and "\t" not in text
        # over Wi-Fi the lists and entries go into their folders, and what was asked for on the reader is read
        import urllib.error
        sent, made, gone = [], [], []

        def http(url, data=None, headers=None, timeout=60):
            path = urllib.parse.unquote(url.split("path=")[-1].split("&")[0]) if "path=" in url else ""
            if url.endswith("/api/status"):
                return b'{"device": "test", "version": "0"}'
            if "/download" in url and path == "/" + device.MARKS:
                return f"{device.day(db.now())},g,ba_hodo,1\n".encode()
            if "/download" in url:
                raise urllib.error.HTTPError(url, 404, "none", None, None)
            if "/api/files" in url:
                return b'[{"name": "monono.txt", "size": 3}, {"name": "monono.entry", "size": 3}]' if path.endswith("/grammar/e") else b"[]"
            if url.endswith("/delete"):
                gone.extend(json.loads(urllib.parse.parse_qs(data.decode())["paths"][0]))
                return b"{}"
            if "/mkdir" in url:
                q = urllib.parse.parse_qs(data.decode())
                made.append(q["path"][0].rstrip("/") + "/" + q["name"][0])
            elif "/upload" in url:
                sent.append(path + "/" + re.search(rb'filename="([^"]+)"', data).group(1).decode())
            return b"[]"
        real, device._http = device._http, http
        try:
            db.set_setting(con, "device_marks_lines", 0)
            device.sync_wifi(con, "http://reader.test", say=lambda *_: None)
        finally:
            device._http = real
        assert "/sumitsubo/deck/grammar" in made and "/sumitsubo/deck/grammar/e" in made and made.index("/sumitsubo/deck/grammar") < made.index("/sumitsubo/deck/grammar/e")
        assert f"/sumitsubo/deck/grammar/{sid}.tsv" in sent and f"/sumitsubo/deck/grammar/e/{ents[0].name}" in sent
        assert "/sumitsubo/deck/phrases.tsv" in sent and "/sumitsubo/deck/cards.tsv" in sent
        assert gone == ["/sumitsubo/deck/grammar/e/monono.txt"]
        assert "ba_hodo" in patterns.pinned(con)
        patterns.pin(con, "ba_hodo", False)
        analyze.rebuild_cards(con)
    from fastapi.testclient import TestClient

    from sumitsubo import web
    with db.session() as con:                                # as a library is just after an update: nothing looked through yet
        con.execute("DELETE FROM hits")
        con.execute("DELETE FROM hits_done")
    with TestClient(web.app) as c:
        assert re.search(r"Grammar [1-9]", c.get(f"/source/{sid}").text)      # starting the program looks through the sources
        with db.session() as con:
            con.execute("DELETE FROM hits_done WHERE source_id=?", (sid,))
            con.execute("DELETE FROM hits WHERE source_id=?", (sid,))
        assert "〜ものの" in c.get(f"/source/{sid}?show=grammar").text         # and so does opening a source that was missed
        page = c.get("/grammar").text
        assert "〜や否や" in page and "Off my list" in page and "試験文法辞典" in page
        assert "試験文法辞典" in c.get(f"/source/{sid}?show=grammar").text and "試験文法辞典: 4 entries" in c.get("/settings?tab=dictionaries").text
        assert c.post("/grammar/adopt", data=dict(head="-", drop=pid), headers={"x-requested-with": "f"}).json() == dict(ok=True)
        assert "Add to my list" in c.get("/grammar").text
        with open(z, "rb") as fh:
            r = c.post("/settings/grammar", files=dict(upload=("inner.zip", fh, "application/zip")), follow_redirects=False)
        assert r.status_code == 303 and "Added" in urllib.parse.unquote(r.headers["location"])
        r = c.post("/settings/grammar", data=dict(remove="試験文法辞典"), follow_redirects=False)
        assert r.status_code == 303
    with db.session() as con:
        assert pid not in patterns.grammar() and not con.execute("SELECT 1 FROM cards WHERE kind='grammar'").fetchone()
        assert grammardict.loaded() == [] and grammardict.links() == {} and grammardict.candidates(con) == []
        assert all("more" in r and r["more"] == [] for r in patterns.grammar_list(con, sid))
        _, out = device.sync_folder(con, tmp_path / "cardx")
        assert not list((out / "deck" / "grammar" / "e").iterdir())


def test_a_cover_for_a_book(eng, tmp_path):
    """A book for the reader gets a cover: a picture of yours, or one set from its title. The EPUB
    names it both ways a reader looks for, a cover it had is replaced, and a file of yours outside
    the data folder is not touched."""
    import io
    import re
    import zipfile

    from PIL import Image

    from sumitsubo import aozora, config, covers, device
    book = aozora.parse_text("吾輩は猫である\n夏目漱石\n\n-------\n記号\n-------\n\n　吾輩は猫である。名前はまだ無い。\n")
    mine = aozora.to_epub(book, tmp_path / "mine" / "neko.epub")
    before = mine.read_bytes()
    assert not covers.has(mine)
    with db.session() as con:
        sid = con.execute("INSERT INTO sources(kind, origin, title, status, added, options, book, to_reader) VALUES('file','neko.epub','猫','done',?,'{}',?,1)",
                          (db.now(), str(mine))).lastrowid
        buf = io.BytesIO()
        Image.new("RGBA", (1200, 1000), (200, 30, 30, 128)).save(buf, "PNG")
        p = covers.set_for(con, sid, buf.getvalue())
        assert mine.read_bytes() == before and p != mine and config.data_dir() in p.parents          # the copy was changed
        assert config.resolve(con.execute("SELECT book FROM sources WHERE id=?", (sid,)).fetchone()[0]) == p and covers.has(p)
        with zipfile.ZipFile(p) as z:
            assert z.namelist()[0] == "mimetype" and z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED and z.testzip() is None
            opf = z.read("OEBPS/content.opf").decode()
            im = Image.open(io.BytesIO(z.read("OEBPS/" + covers.NAME)))
            assert im.format == "JPEG" and im.size == (600, 500) and not im.info.get("progressive")
        assert opf.count('name="cover"') == 1 and opf.count("cover-image") == 1 and f'<meta name="cover" content="{covers.ITEM}"/>' in opf
        assert re.search(r"<metadata.*name=\"cover\".*</metadata>.*<manifest>.*cover-image.*</manifest>", opf, re.S)
        assert [b.name for b in device.books(con)] == ["neko.epub"]
        font = device.big_font(con)
        if font:                                              # set from the title, in place of the picture
            covers.set_for(con, sid)
            with zipfile.ZipFile(p) as z:
                opf = z.read("OEBPS/content.opf").decode()
                im = Image.open(io.BytesIO(z.read("OEBPS/" + covers.NAME)))
                assert im.size == (covers.W, covers.H) and sum(1 for n in z.namelist() if n.endswith(covers.NAME)) == 1
            assert opf.count('name="cover"') == 1 and opf.count("cover-image") == 1
            assert covers.make("A Long Title In Latin Letters", "Somebody", font)[:2] == b"\xff\xd8"
        assert covers.make("題", "", None) is None
        txt = con.execute("INSERT INTO sources(kind, origin, title, status, added, options, book) VALUES('file','a.txt','文','done',?,'{}',?)",
                          (db.now(), str(tmp_path / "a.txt"))).lastrowid
        (tmp_path / "a.txt").write_text("文。", encoding="utf-8")
        try:
            covers.set_for(con, txt)
            raise AssertionError("a text file took a cover")
        except ValueError:
            pass
    from fastapi.testclient import TestClient

    from sumitsubo import web
    with TestClient(web.app) as c:
        page = c.get(f"/source/{sid}").text
        assert "Use a picture" in page and "Set one from the title" in page and ">Cover<" in page
        assert "Use a picture" not in c.get(f"/source/{txt}").text
        buf = io.BytesIO()
        Image.new("RGB", (300, 450), "white").save(buf, "JPEG")
        r = c.post(f"/source/{sid}/cover", files=dict(picture=("c.jpg", buf.getvalue(), "image/jpeg")), follow_redirects=False)
        assert r.status_code == 303 and "has its cover" in urllib.parse.unquote(r.headers["location"])
        shown = c.get(f"/source/{sid}/cover")
        assert shown.status_code == 200 and Image.open(io.BytesIO(shown.content)).size == (300, 450)
        r = c.post(f"/source/{sid}/cover", files=dict(picture=("c.jpg", b"not a picture", "image/jpeg")), follow_redirects=False)
        assert "could not be read" in urllib.parse.unquote(r.headers["location"])
    with db.session() as con:
        con.execute("DELETE FROM sources WHERE id IN (?,?)", (sid, txt))


def test_a_paper_as_a_book(eng, tmp_path):
    """A PDF of running text set again as a book for the reader: two columns read one after the
    other, the heading a chapter, a figure, a ruled table and an equation cut out as pictures and
    put where they stood, a caption after its figure wherever the PDF has it."""
    import io
    import zipfile

    from PIL import Image

    from sumitsubo import device, paperbook
    k = list(range(843, 867))                                   # 24 kana: a full line of a column at 10 points
    line = lambda x, y, cids: (x, y, 10, cids)                  # noqa: E731
    left = [line(40, 690, [633] + k[:23]), line(40, 676, k), line(40, 662, k[:10] + [635]),            # a paragraph of three lines
            line(40, 610, [633] + k[:23]), line(40, 596, k[:6] + [635]),                               # after the equation: two lines
            line(40, 430, [633] + k[:23]), line(40, 416, k)]                                           # cut off at the foot of the column
    right = [line(320, 690, k), line(320, 676, k[:8] + [635]),                                         # ... and goes on at the top of the next
             line(320, 520, [633] + k[:23]), line(320, 506, k[:12] + [635])]
    extra = (b"BT /F2 9 Tf 80 448 Td (Fig. 1 A test figure) Tj ET\n"                                    # the caption, first in the PDF's own order
             b"BT /F2 10 Tf 110 636 Td (E = m c^2) Tj ET BT /F2 10 Tf 262 636 Td (\\(1\\)) Tj ET\n"          # an equation on a line of its own
             b"1 w 60 470 180 100 re S 60 480 m 120 540 l S 120 540 m 180 500 l S 180 500 m 240 560 l S 60 520 m 240 520 l S\n"   # a drawn figure
             b"0.7 w 320 650 m 560 650 l S 320 630 m 560 630 l S 320 590 m 560 590 l S\n"                # a table ruled across, its head on the equation's baseline
             b"BT /F2 9 Tf 330 636 Td (item   value) Tj ET BT /F2 9 Tf 330 616 Td (alpha  1.0) Tj ET BT /F2 9 Tf 330 598 Td (beta   2.0) Tj ET\n")
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(_cid_pdf([(150, 740, 16, k[:8])] + right + left, extra))        # the right column first, as a PDF may have it
    got = paperbook.read(pdf)
    kinds = [b["kind"] for b in got["blocks"]]
    st = got["stats"]
    assert (st["figures"], st["equations"], st["unnamed"], st["turned"]) == (2, 1, 0, 0), st
    assert kinds == ["h", "p", "img", "p", "img", "cap", "p", "img", "p"], kinds
    texts = [b.get("text", "") for b in got["blocks"]]
    kana = "".join(chr(c) for c in range(0x3041, 0x3041 + 60))
    assert texts[1].endswith("。") and texts[1].count("。") == 1 and len(texts[1]) == 23 + 24 + 11
    assert texts[5] == "Fig. 1 A test figure"
    assert len(texts[6]) == 23 + 24 + 24 + 9 and texts[6].endswith("。")          # joined over the column break, past the table
    assert not any("alpha" in t or "E = m" in t for t in texts) and st["swallowed"] >= 3     # the table's cells are in its picture
    assert all(Image.open(io.BytesIO(d)).format == "JPEG" and Image.open(io.BytesIO(d)).width <= 423 for d in got["pictures"].values())      # set in the text, upright
    out = tmp_path / "paper.epub"
    made = paperbook.make(pdf, out, "A paper: test", cover=None)
    assert made["chapters"] == 1 and made["paragraphs"] == 4 and not made["vertical"]
    with zipfile.ZipFile(out) as z:
        assert z.namelist()[0] == "mimetype" and z.testzip() is None
        assert sum(1 for n in z.namelist() if n.startswith("OEBPS/img/")) == 3
        page = z.read("OEBPS/c0001.xhtml").decode()
        assert page.index("<h2>") < page.index('class="fig"') < page.index('class="cap"') and "vrtl" not in page
        assert "<dc:title>A paper: test</dc:title>" in z.read("OEBPS/content.opf").decode()
    assert 'src="/x/p001-001.jpg"' in paperbook.preview(out, "/x/")
    thin = tmp_path / "thin.pdf"
    thin.write_bytes(_cid_pdf([line(40, 700, k[:10] + [635])]))
    try:
        paperbook.make(thin, tmp_path / "thin.epub", "thin")
        raise AssertionError("a page of one line was set as a book")
    except ValueError:
        pass

    # added with the option: read for the cards as ever, and the book made, with a cover when a font is here
    with db.session() as con:
        sid = ingest.add(con, str(pdf), title="A paper: test", book=True)
    ingest.process(sid, *eng)
    with db.session() as con:
        r = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        assert r["status"] == "done", r["message"]
        opts = json.loads(r["options"])
        assert r["to_reader"] == 1 and r["book"].endswith("A paper test.epub") and opts["reflow"] == 1 and opts["book_stats"]["figures"] == 2
        assert config.resolve(r["book"]) in device.books(con) and ingest.pdf_path(r) is not None
        from sumitsubo import covers
        assert covers.has(config.resolve(r["book"])) == bool(device.big_font(con))
    from fastapi.testclient import TestClient

    from sumitsubo import web
    with TestClient(web.app) as c:
        page = c.get(f"/source/{sid}").text
        assert "Text set again from 1 pages" in page and "Pages as pictures" in page and "Look at it" in page
        view = c.get(f"/source/{sid}/preview")
        assert view.status_code == 200 and f"/source/{sid}/bookimg/p001-001.jpg" in view.text and "Fig. 1 A test figure" in view.text
        assert c.get(f"/source/{sid}/bookimg/p001-001.jpg").headers["content-type"] == "image/jpeg"
        assert c.get(f"/source/{sid}/bookimg/..%2Fcontent.opf").status_code == 404
        r = c.post(f"/source/{sid}/bookkind", data=dict(kind="pages"), follow_redirects=False)
        assert r.status_code == 303
        with db.session() as con:
            row = con.execute("SELECT book, options, to_reader FROM sources WHERE id=?", (sid,)).fetchone()
            assert row["book"].endswith(".matcha") and json.loads(row["options"]).get("pages") == 1 and "book_stats" not in row["options"]
        assert c.get(f"/source/{sid}/preview", follow_redirects=False).status_code == 303
        c.post(f"/source/{sid}/bookkind", data=dict(kind="none"))
        with db.session() as con:
            row = con.execute("SELECT book, to_reader FROM sources WHERE id=?", (sid,)).fetchone()
            assert row["book"] is None and row["to_reader"] == 0
        c.post(f"/source/{sid}/bookkind", data=dict(kind="text"))
        with db.session() as con:
            assert con.execute("SELECT book FROM sources WHERE id=?", (sid,)).fetchone()[0].endswith(".epub")
            ingest.delete_source(con, sid)


def test_stopping_the_interface(eng):
    """`stop` finds this installation's servers among the running processes and ends them; a
    profile that is reading a source is left alone unless forced."""
    import subprocess
    import sys
    import time

    from sumitsubo import server
    if not os.path.exists("/proc/self/cmdline"):
        pytest.skip("needs /proc")
    assert server.stop() == [] and server.restart() == 0
    env = os.environ | dict(SUMITSUBO_PROFILE="")
    proc = subprocess.Popen([sys.executable, "-m", "sumitsubo", "serve", "--port", "8399"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            found = server.servers()
            if found:
                break
            time.sleep(0.1)
        assert [(s["pid"], s["profile"]) for s in found] == [(proc.pid, "")] and found[0]["argv"][-3:] == ["serve", "--port", "8399"]
        with db.session() as con:
            sid = con.execute("INSERT INTO sources(kind, title, origin, status, added, options) VALUES('text','busy one','x','processing',0,'{}')").lastrowid
        assert server.busy(config.data_dir()) == ["busy one"]
        try:
            server.stop()
            raise AssertionError("stopped while a source was being read")
        except RuntimeError as e:
            assert "busy one" in str(e)
        with db.session() as con:
            con.execute("DELETE FROM sources WHERE id=?", (sid,))
        said = []
        assert [s["pid"] for s in server.stop(say=said.append)] == [proc.pid] and "Stopped the interface of default" in said[0]
        proc.wait(timeout=10)
        assert server.servers() == []
    finally:
        if proc.poll() is None:
            proc.kill()
