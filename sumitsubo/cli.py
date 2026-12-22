"""Command line: profile, setup, serve, paper, deck, sync, card-setup, add, status, score, export-anki, pack, glossary, pairs, priority, say, talk, families, grammar, grammar-dict, phrases, contrast, frequency, import, level."""
import argparse
import json
from pathlib import Path

from . import analyze, cards, config, db, dictdata, families, frequency, grammardict, imports, ingest, memory, patterns, say


def _engine():
    from .parser import Parser  # noqa: PLC0415
    with db.session() as con:
        gloss = db.setting(con, "gloss_dict")
    dic = dictdata.Dictionary(gloss_dict=gloss)
    return dic, Parser(dic)


def _line(c: dict) -> str:
    c = analyze.normalise_score(c)
    return (f"{c['readable']:5.1f}% readable  ({c['pct']['mature']:4.1f} mature, {c['pct']['young']:4.1f} young, "
            f"{c['pct']['queued'] + c['pct']['new']:4.1f} new)  {c['kanji_new']:3d} new kanji readings  ({c['tier']})")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sumitsubo", description="Mine Japanese material into word, listening and kanji cards.")
    ap.add_argument("--profile", metavar="NAME", help="work in this profile instead of the default one (see: sumitsubo profile)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("profile", help="several libraries side by side, each with its own sources, progress and reader")
    s.add_argument("action", nargs="?", choices=("list", "add"), default="list")
    s.add_argument("name", nargs="?", help="for add: up to 20 lower-case letters, digits and hyphens")
    s = sub.add_parser("new-list", help="an empty word list, for words looked up in the reader's Dictionary (one per paper book, say)")
    s.add_argument("name")
    s = sub.add_parser("setup", help="download dictionary data and build the dictionary")
    s.add_argument("--jmdict"), s.add_argument("--kanjidic"), s.add_argument("--jlpt-dir")
    s.add_argument("--kradfile", help="kanji to parts (kradfile-*.json.zip from jmdict-simplified), instead of downloading")
    s.add_argument("--radkfile", help="parts and their strokes (radkfile-*.json.zip), instead of downloading")
    s.add_argument("--from-jamdict", action="store_true", help="build from the jamdict-data package (development)")
    s.add_argument("--no-frequency", action="store_true", help="do not download the word frequency list")
    s.add_argument("--no-paper", action="store_true", help="do not fetch NDLOCR-Lite, the reader for photographed pages (about 160 MB)")
    s = sub.add_parser("serve", help="start the browser interface")
    s.add_argument("--host", default="127.0.0.1"), s.add_argument("--port", type=int, help="default: 8378, or the profile's own")
    s.add_argument("--all", action="store_true", help="serve every profile, each on its own port")
    s.add_argument("--phone", action="store_true", help="also let a phone on the same network send page photos (opens the upload page, and only that, to the local network)")
    s = sub.add_parser("deck", help="write the deck a Sumitsubo Reader device studies from")
    s.add_argument("dest", nargs="?", help="folder to write into (default: the data folder's device/); copy its sumitsubo/ to the card")
    s = sub.add_parser("sync", help="exchange with a Sumitsubo Reader device: take in its reviews, send it the deck")
    s.add_argument("where", nargs="?",
                   help="the device's address while it shows File Transfer (default http://sumitsubo.local; a profile's reader is at http://sumitsubo-NAME.local), or the folder of its card in a reader")
    s.add_argument("--force", action="store_true", help="also when the card was last written by another profile")
    s = sub.add_parser("card-setup", help="prepare a card for a Sumitsubo Reader once: Matcha's Japanese dictionary and fonts, and the deck")
    s.add_argument("card", help="the folder of the card in a reader (or the folder the simulator uses)")
    s.add_argument("--force", action="store_true", help="also when the card was last written by another profile")
    s.add_argument("--from", dest="source", metavar="FOLDER", help="copy the dictionary and fonts from another card (or the simulator's folder) instead of downloading them")
    s.add_argument("--repair", action="store_true", help="check every dictionary and font file on the card against the release, and write again those that differ (after a card was taken out too soon)")
    s.add_argument("--no-fonts", action="store_true", help="leave out the Japanese fonts (95 MB); the built-in font is plainer and lacks rare kanji")
    sub.add_parser("paper", help="fetch NDLOCR-Lite, the reader for photographed pages, by itself (setup does this too)")
    s = sub.add_parser("add", help="add and process a source: a link, a file, or text")
    s.add_argument("target", nargs="?"), s.add_argument("--text"), s.add_argument("--title"), s.add_argument("--tags", default="")
    s.add_argument("--series", default=""), s.add_argument("--media", help="recording that goes with a subtitle file")
    s.add_argument("--pages", action="store_true", help="a PDF picture book: send its pages to the reader as they are, with word lookup on them")
    s.add_argument("--skip-pages", default="", metavar="PAGES", help='pages of a PDF whose text is not read, as "2,11-12" (with --pages the guide, colophon and licence pages are left out already)')
    s.add_argument("--book", action="store_true", help="a PDF paper or article: send its text to the reader as a book, with figures, tables and equations as pictures")
    s.add_argument("--reader", action="store_true", help="also send the book to the reader device at the next sync (Aozora Bunko links; EPUB, text and Markdown files)")
    sub.add_parser("status", help="list sources with their difficulty")
    sub.add_parser("tidy", help="check the sentences already in the library: remove stray symbols, set aside reference entries and other text that is not a sentence")
    s = sub.add_parser("score", help="score a file or text without adding it")
    s.add_argument("target")
    s = sub.add_parser("export-anki", help="write an Anki deck file")
    s.add_argument("out")
    s.add_argument("--source", type=int, action="append", help="source number (see status); repeat for several")
    s.add_argument("--tag", action="append", help="include every source with this tag; repeat for several")
    s.add_argument("--kind", action="append", choices=["word", "listen", "kanji", "colloc", "produce", "grammar"], help="only these card kinds (produce: the \"say it\" cards)")
    s.add_argument("--deck", default="Sumitsubo", help="name of the Anki deck (default: Sumitsubo)")
    s.add_argument("--one-deck", action="store_true", help="put everything in one deck instead of a sub-deck per source")
    s.add_argument("--mature", action="store_true", help="also write mature cards (in Anki they would start as new)")
    s.add_argument("--progress", action="store_true", help="carry each card's memory, due day and reviews, so Anki continues where you are (includes mature cards)")
    s = sub.add_parser("pack", help="write device packs to <data>/packs")
    s.add_argument("--source", type=int, action="append")
    s = sub.add_parser("glossary", help="load a tab-separated glossary: term, reading, meaning")
    s.add_argument("file")
    s = sub.add_parser("pairs", help="load a collocation pair list: noun, particle, verb [, strength, meaning], tab-separated")
    s.add_argument("file")
    s = sub.add_parser("priority", help="set a source's priority: 1 first, 2 normal, 3 later")
    s.add_argument("source", type=int), s.add_argument("n", type=int, choices=(1, 2, 3))
    s = sub.add_parser("say", help="mark words as ones you need to say: each gets a card that asks for the Japanese. Without a word, list them")
    s.add_argument("words", nargs="*"), s.add_argument("--off", action="store_true", help="take the mark back")
    s = sub.add_parser("talk", help="say that a source is the script of a talk you will give: its words come first and are marked as ones to say")
    s.add_argument("source", type=int), s.add_argument("--date", help="the day of the talk, as 2027-02-20")
    s.add_argument("--off", action="store_true", help="it is no longer one")
    s = sub.add_parser("cover", help="give the book of a source a cover for the reader: a picture, or without one a cover set from its title")
    s.add_argument("source", type=int, nargs="?"), s.add_argument("picture", nargs="?", help="a picture file (JPEG, PNG, ...)")
    s.add_argument("--all", action="store_true", help="every book that has no cover gets one set from its title; books with a cover are left as they are")
    s = sub.add_parser("book", help="the book a PDF source sends to the reader: its text set again (the default), its pages as pictures, or none")
    s.add_argument("source", type=int), s.add_argument("--pages", action="store_true"), s.add_argument("--none", action="store_true")
    s = sub.add_parser("stop", help="stop the browser interface of this profile (--all: of every profile)")
    s.add_argument("--all", action="store_true"), s.add_argument("--force", action="store_true", help="also while a source is being read")
    s = sub.add_parser("restart", help="stop the browser interface and start it again as it was started (--all: of every profile), as after an update")
    s.add_argument("--all", action="store_true"), s.add_argument("--force", action="store_true", help="also while a source is being read")
    s = sub.add_parser("families", help="list the word families of your sources, or the one a block or a word is in")
    s.add_argument("block", nargs="?", default="")
    s = sub.add_parser("grammar", help="the grammar list of a source: the patterns it uses, how often, with a sentence of its own")
    s.add_argument("source", type=int), s.add_argument("--pin", metavar="ID", action="append", default=[], help="make this pattern a card")
    s.add_argument("--unpin", metavar="ID", action="append", default=[], help="take its card away")
    s = sub.add_parser("grammar-dict", help="add a grammar dictionary of your own in Yomitan format (a zip, or its folder); without a file, list them")
    s.add_argument("path", nargs="?"), s.add_argument("--remove", metavar="TITLE", help="take a dictionary away")
    s.add_argument("--candidates", action="store_true", help="headwords of your dictionaries that the list of patterns lacks and your sources use")
    s.add_argument("--adopt", metavar="HEADWORD", action="append", default=[], help="add such a headword to your own list of patterns")
    s.add_argument("--drop", metavar="ID", action="append", default=[], help="take a pattern off your own list")
    s = sub.add_parser("phrases", help="the set phrases of talks by the job each does, and how often your sources use them")
    s.add_argument("--say", metavar="ID", action="append", default=[], help="mark this phrase as one you need to say")
    s.add_argument("--off", metavar="ID", action="append", default=[], help="take the mark back")
    sub.add_parser("contrast", help="list the contrast cards")
    s = sub.add_parser("frequency", help="load a word frequency list; without a file, download Jiten's once")
    s.add_argument("file", nargs="?", help="a CSV file or a frequency dictionary in Yomitan format (.zip)")
    s.add_argument("--refresh", action="store_true", help="download a fresh copy even if one is already saved")
    s = sub.add_parser("import", help="bring in progress from an Anki deck file, a Renshuu export or a word list")
    s.add_argument("file", nargs="?", help=".apkg or .colpkg (Anki), .json (Renshuu export), or a text/CSV list")
    s.add_argument("--renshuu-key", help="fetch from Renshuu with this API key instead of reading a file")
    s.add_argument("--renshuu-sentences", type=int, default=0, metavar="N",
                   help="Renshuu: also fetch an example sentence for up to N studied words (one request each)")
    s.add_argument("--anki-running", action="store_true", help="read from Anki while it is open (AnkiConnect add-on)")
    s.add_argument("--take", choices=["progress", "studied", "all"], default="progress",
                   help="progress: memory states only (default); studied: also bring the studied cards; all: also the cards not started")
    s = sub.add_parser("level", help="set the level assumed known: 5 (N5) to 1 (N1), 0 for nothing")
    s.add_argument("n", type=int, choices=range(0, 6))
    a = ap.parse_args(argv)

    import os  # noqa: PLC0415
    if a.profile is not None:
        os.environ["SUMITSUBO_PROFILE"] = "" if a.profile in ("", "default") else a.profile.strip().lower()
    known = {p["name"] for p in config.profiles()}
    if config.profile() not in known:
        raise SystemExit(f"There is no profile named {config.profile()}. Create it with: sumitsubo profile add {config.profile()}")
    if a.cmd in ("stop", "restart"):
        from . import server  # noqa: PLC0415
        try:
            n = server.restart(a.all, a.force) if a.cmd == "restart" else len(server.stop(a.all, a.force))
        except RuntimeError as e:
            raise SystemExit(str(e)) from None
        if not n:
            print("No interface is running" + ("." if a.all else f" for {config.profile() or 'the default profile'}. (--all looks at every profile.)"))
        return
    if a.cmd == "profile":
        if a.action == "add":
            if not a.name:
                raise SystemExit("Give the new profile a name: sumitsubo profile add NAME")
            try:
                made = config.add_profile(a.name)
            except ValueError as e:
                raise SystemExit(str(e)) from None
            print(f"Created the profile {made['name']} in {made['path']}.")
            print(f"Build its dictionary once:   sumitsubo --profile {made['name']} setup")
            print(f"Then use it:                 sumitsubo --profile {made['name']} serve     (http://127.0.0.1:{made['port']})")
            return
        for p in config.profiles():
            mark = "*" if p["name"] == config.profile() else " "
            print(f"{mark} {p['name'] or 'default':20s}  http://127.0.0.1:{p['port']}   {p['path']}")
        return
    if a.cmd == "serve" and a.all:
        import subprocess  # noqa: PLC0415
        import sys  # noqa: PLC0415
        if a.phone or a.port:
            raise SystemExit("--all gives every profile its own port; use it without --port and --phone.")
        procs = []
        for p in config.profiles():
            if not (p["path"] / "dict.sqlite").exists():
                print(f"Skipping {p['name'] or 'default'}: no dictionary yet (sumitsubo --profile {p['name'] or 'default'} setup).")
                continue
            procs.append(subprocess.Popen([sys.executable, "-m", "sumitsubo", "--profile", p["name"] or "default", "serve", "--host", a.host]))
        try:
            for pr in procs:
                pr.wait()
        except KeyboardInterrupt:
            for pr in procs:
                pr.terminate()
        return

    if a.cmd == "new-list":
        from . import device  # noqa: PLC0415
        with db.session() as con:
            try:
                device.new_list(con, a.name)
            except ValueError as e:
                raise SystemExit(str(e)) from None
        print(f"Created the list {a.name}. It is offered in the reader's Dictionary after the next sync.")
        return
    if a.cmd == "setup":
        dictdata.build(a.jmdict, a.kanjidic, a.jlpt_dir, a.from_jamdict)
        db.init()
        comp = dictdata.components(fetch=True, kradfile=a.kradfile, radkfile=a.radkfile)
        print(f"Kanji parts ready: {len(comp['kanji'])} kanji, {len(comp['strokes'])} parts." if comp
              else "Kanji parts not loaded. They are optional (finding a kanji by its parts on the reader); run setup again later.")
        if not a.no_frequency and not frequency.current()["ranks"]:
            try:
                f = frequency.install()
                print(f"Word frequency list ready: {f['ranks']} words ({f['name']}).")
            except Exception as e:  # noqa: BLE001 - optional; only a tie-breaker
                print(f"Word frequency list not loaded ({e}). It is optional; add one later with: sumitsubo frequency [FILE]")
        from . import ndl  # noqa: PLC0415
        if ndl.available():
            print("Reader for photographed pages (NDLOCR-Lite): already installed.")
        elif not a.no_paper:
            try:
                ndl.install(lambda stage, *_: print(stage + " ..."))
                print("Reader for photographed pages (NDLOCR-Lite) ready.")
            except Exception as e:  # noqa: BLE001 - everything else works without it
                print(f"Reader for photographed pages not installed ({e}). Everything else works; try again later with: sumitsubo paper")
        return
    db.init()
    with db.session() as con:
        if memory.migrate(con):                  # data from before 0.2.0
            if db.setting(con, "imports_stale") == "1" and dictdata.db_path().exists():
                imports.reapply_all(con, dictdata.Dictionary(gloss_dict=db.setting(con, "gloss_dict")))
            analyze.rebuild_cards(con)
            print("Converted your data to version 0.2.0: \"known\" is now a memory state, as in Anki.")
        elif con.execute("SELECT 1 FROM cards WHERE kind<>'kanji' LIMIT 1").fetchone() and not con.execute("SELECT 1 FROM card_sentences LIMIT 1").fetchone():
            analyze.rebuild_cards(con)           # sentence pools, new in 0.2.1
            ingest.cut_clips(con)
        if db.setting(con, "colloc_backfilled") != "1" and dictdata.db_path().exists() and a.cmd != "serve":
            analyze.backfill_collocations(con, dictdata.Dictionary(gloss_dict=db.setting(con, "gloss_dict")))   # new in 0.3.0
            analyze.rebuild_cards(con)
        if db.setting(con, "registers_backfilled") != "1" and dictdata.db_path().exists() and a.cmd != "serve":
            analyze.backfill_registers(con, dictdata.Dictionary(gloss_dict=db.setting(con, "gloss_dict")))      # new in 0.3.1
            analyze.rebuild_cards(con)
    if a.cmd == "serve":
        import uvicorn  # noqa: PLC0415
        a.port = a.port or config.port()
        os.environ["SUMITSUBO_PORT"] = str(a.port)
        print(f"Sumitsubo{' (' + config.profile() + ')' if config.profile() else ''} is at http://127.0.0.1:{a.port}   (data: {config.data_dir()})")
        if a.phone:
            from . import web  # noqa: PLC0415
            os.environ["SUMITSUBO_PHONE"] = "1"
            a.host = "0.0.0.0"  # noqa: S104 - on purpose; web.py refuses everything but the upload page from outside
            with db.session() as con:
                link = web.phone_link(con)
            print(f"Phone upload page: {link or 'no network address found'}   (or scan the code on the Inbox page)")
        elif a.host not in ("127.0.0.1", "localhost", "::1"):
            os.environ["SUMITSUBO_OPEN"] = "1"     # asked for by name: the whole interface, to whoever can reach it
        uvicorn.run("sumitsubo.web:app", host=a.host, port=a.port, log_level="warning")
    elif a.cmd == "tidy":
        from . import quality  # noqa: PLC0415
        with db.session() as con:
            found = quality.sweep(con)
            if found["set_aside"] or found["cleaned"]:
                analyze.rebuild_cards(con)
            db.set_setting(con, "quality_sweep", "1")
        print(f"{found['cleaned']} sentences cleaned, {found['set_aside']} set aside (Cards, Suspended, Bad sentences: each can be brought back)")
    elif a.cmd == "deck":
        from . import device  # noqa: PLC0415
        with db.session() as con:
            out = device.write(con, Path(a.dest) if a.dest else None)
        print(f"Wrote {out}. Copy that sumitsubo folder to the root of the device's card.")
    elif a.cmd == "sync":
        from . import device  # noqa: PLC0415

        a.where = a.where or f"http://{config.reader_host()}.local"
        try:
            with db.session() as con:
                if a.where.startswith("http"):
                    device.sync_wifi(con, a.where, print, _engine, force=a.force)
                    print("The device has the new deck. Leave File Transfer and open Study.")
                else:
                    st, out = device.sync_folder(con, Path(a.where).expanduser(), print, _engine, force=a.force)
        except device.OtherProfile as e:
            raise SystemExit(str(e)) from None
        except OSError as e:
            if not a.where.startswith("http"):
                raise
            raise SystemExit(f"No device answered at {a.where} ({getattr(e, 'reason', e)}). Put the reader on File Transfer, on the "
                             "same network as this computer, and check the address it shows.") from None
    elif a.cmd == "card-setup":
        from . import device  # noqa: PLC0415
        try:
            with db.session() as con:
                device.card_setup(con, Path(a.card), print, fonts=not a.no_fonts, force=a.force, source=Path(a.source) if a.source else None, repair=a.repair)
        except device.OtherProfile as e:
            raise SystemExit(str(e).replace("sync ...", "card-setup ...")) from None
        except (FileNotFoundError, ValueError) as e:
            raise SystemExit(str(e)) from None
        print("The card is ready. Later, `sumitsubo sync` with the same folder keeps it up to date.")
    elif a.cmd == "paper":
        from . import ndl  # noqa: PLC0415
        ndl.install(lambda stage, *_: print(stage + " ..."))
        print(f"NDLOCR-Lite is installed in {ndl.home()}. Page photos are now read with it.")
    elif a.cmd == "add":
        dic, parser = _engine()
        with db.session() as con:
            sid = ingest.add(con, a.target, text=a.text, title=a.title, tags=a.tags, series=a.series, media=a.media, reader=a.reader, pages=a.pages, skip=a.skip_pages, book=a.book)
        ingest.process(sid, dic, parser)
        with db.session() as con:
            r = con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
            if r["status"] != "done":
                print(f"[error] {r['title']}: {r['message']}")
                return 1
            n = {k: v for k, v in con.execute("SELECT kind, COUNT(*) FROM cards WHERE source_id=? GROUP BY kind", (sid,))}
            print(f"[done] {r['title']}: {r['n_sentences']} sentences; cards: {n.get('word', 0) + n.get('colloc', 0)} word, "
                  f"{n.get('listen', 0)} listening, {n.get('kanji', 0)} kanji")
            print("  when added:", _line(json.loads(r["added_score"])))
    elif a.cmd == "status":
        with db.session() as con:
            when = analyze.projection(con)
            for r in con.execute("SELECT * FROM sources ORDER BY id"):
                if r["status"] == "done":
                    c, w = analyze.coverage(con, r["id"]), when[r["id"]]
                    print(f"{r['id']:3d}  {_line(c)}  {r['title']}")
                    print(f"       {c['sentences']['readable']} of {c['sentences']['total']} sentences readable; priority {analyze.PRIORITY[r['priority'] or 2].lower()}; "
                          + (f"{w['new_words']} new words, all introduced by {w['introduced']}" if w["new_words"] else "nothing new left to introduce"))
                else:
                    print(f"{r['id']:3d}  [{r['status']}] {r['title']}: {r['message'] or r['stage'] or ''}")
    elif a.cmd == "score":
        dic, parser = _engine()
        if ingest.is_url(a.target) or Path(a.target).exists():
            fake = dict(id=0, origin=a.target if ingest.is_url(a.target) else str(Path(a.target).resolve()), kind=ingest.classify(a.target))
            sentences = [x["text"] for x in ingest.sentences_for(fake)[0]]
        else:
            sentences = [x["text"] for x in ingest._split_plain(a.target)]
        with db.session() as con:
            print(_line(analyze.score_text(con, dic, parser, sentences)), f" [{len(sentences)} sentences]")
    elif a.cmd == "export-anki":
        with db.session() as con:
            res = cards.export_anki(con, Path(a.out).resolve(), a.source, a.tag, a.kind, a.deck, not a.one_deck, a.mature, a.progress)
        if a.progress:
            print(f"{res['cards']} cards carry their memory, with {res['reviews']} reviews of history")
        print(f"Wrote {res['notes']} notes from {res['sources']} source(s) in {res['decks']} deck(s), {res['audio']} audio clips: {res['file']}")
    elif a.cmd == "pack":
        with db.session() as con:
            for sid in a.source or [r[0] for r in con.execute("SELECT id FROM sources WHERE status='done'")]:
                print("Wrote", cards.write_pack(con, sid))
            print("Wrote the settings and contrast cards to", cards.write_shared(con))
    elif a.cmd == "pairs":
        print(f"Loaded {dictdata.add_pairs(a.file)} collocation pairs. Process a source again to find them in it.")
    elif a.cmd == "priority":
        with db.session() as con:
            con.execute("UPDATE sources SET priority=? WHERE id=?", (a.n, a.source))
        print(f"Source {a.source}: priority {analyze.PRIORITY[a.n].lower()}.")
    elif a.cmd == "say":
        with db.session() as con:
            for w in a.words:
                found = say.find(con, w)
                if not found or not found[0]["met"]:
                    print(f"{w}: not a word of your sources.")
                    continue
                say.mark(con, found[0]["id"], not a.off)
                print(f"{found[0]['lemma']}【{found[0]['reading']}】: " + ("no longer to say." if a.off else "to say."))
            if a.words:
                analyze.rebuild_cards(con)
            n = say.counts(con)
            print(f"{n['marked']} words to say: {n['mature']} mature, {n['young']} young, {n['new']} not started; "
                  f"up to {say.cap(con)} are learned at one time.")
            if not a.words:
                for r in con.execute("""SELECT i.lemma, i.reading, i.gloss, s.origin FROM say s JOIN items i ON i.id=s.item_id
                                        WHERE s.off=0 ORDER BY s.ts, i.id"""):
                    print(f"  {r['lemma']}【{r['reading']}】 {say.prompt(r['gloss'])}" + ("   (from a talk)" if (r["origin"] or "").startswith("talk:") else ""))
    elif a.cmd == "book":
        with db.session() as con:
            s = con.execute("SELECT * FROM sources WHERE id=? AND status='done'", (a.source,)).fetchone()
            path = ingest.pdf_path(s) if s else None
            if not path:
                raise SystemExit(f"Source {a.source} is not a finished PDF source whose file is still in the data folder.")
            if a.none:
                opts = {k: v for k, v in json.loads(s["options"] or "{}").items() if k not in ("pages", "reflow", "page_count", "book_stats", "book_note")}
                con.execute("UPDATE sources SET book=NULL, to_reader=0, options=? WHERE id=?", (json.dumps(opts), a.source))
                print("No book is sent for this source.")
            else:
                try:
                    up = ingest.pdf_book(s, path, "pages" if a.pages else "text")
                except ValueError as e:
                    raise SystemExit(str(e)) from None
                con.execute("UPDATE sources SET book=?, options=?, to_reader=1 WHERE id=?", (up["book"], up["options"], a.source))
                b = json.loads(up["options"]).get("book_stats")
                print(f"{Path(up['book']).name}: " + (f"{b['chapters']} chapters, {b['paragraphs']} paragraphs, {b['figures']} figures and tables, {b['equations']} equations "
                                                       f"and {b['unnamed']} unreadable paragraphs as pictures." if b else "its pages as pictures.") + " It goes to the reader at the next sync.")
    elif a.cmd == "cover":
        from . import covers  # noqa: PLC0415
        if a.all:
            with db.session() as con:
                done = 0
                for r in con.execute("SELECT id, title, book FROM sources WHERE book IS NOT NULL AND status='done' ORDER BY id").fetchall():
                    p = config.resolve(r["book"])
                    if not p or p.suffix.lower() != ".epub" or not p.exists() or covers.has(p):
                        continue
                    try:
                        covers.set_for(con, r["id"])
                        done += 1
                        print(f"  {r['id']}  {r['title']}")
                    except (ValueError, OSError) as e:
                        print(f"  {r['id']}  {r['title']}: {e}")
                print(f"{done} books were given a cover." + (" They go to the reader at the next sync." if done else " Every book that can have one has one."))
            return
        if a.source is None:
            raise SystemExit("Name a source (`sumitsubo status` lists them), or use --all.")
        with db.session() as con:
            try:
                p = covers.set_for(con, a.source, Path(a.picture).expanduser().read_bytes() if a.picture else None)
            except (ValueError, OSError) as e:
                raise SystemExit(str(e)) from None
            print(f"{p.name} has its cover. It goes to the reader at the next sync.")
    elif a.cmd == "talk":
        with db.session() as con:
            src = con.execute("SELECT title FROM sources WHERE id=? AND status='done'", (a.source,)).fetchone()
            if not src:
                raise SystemExit(f"There is no finished source {a.source}. `sumitsubo status` lists them.")
            try:
                say.set_talk(con, a.source, not a.off, a.date)
            except ValueError:
                raise SystemExit(f"{a.date} is not a date. Write it as 2027-02-20.") from None
            analyze.rebuild_cards(con)
            f = say.figures(con, a.source)
            if not f:
                print(f"{src['title']}: no longer a talk you will give.")
            else:
                left = f"; {f['days']} days left" + (f", {f['pace']} to start each day" if f["pace"] else "") if f["days"] is not None and f["days"] > 0 else ""
                print(f"{src['title']}: a talk you will give. {f['words']} words to say, {f['started']} started, {f['pct']}% sayable today{left}.")
    elif a.cmd == "grammar":
        with db.session() as con:
            analyze.rebuild_cards(con) if patterns.scan(con) else None
            for pid, on in [(p, True) for p in a.pin] + [(p, False) for p in a.unpin]:
                if pid not in patterns.grammar():
                    raise SystemExit(f"There is no pattern {pid}. The ids are in the first column of the list.")
                patterns.pin(con, pid, on, a.source)
            if a.pin or a.unpin:
                analyze.rebuild_cards(con)
            rows = patterns.grammar_list(con, a.source, shown=1)
            for g in rows:
                print(f"{g['id']:18} {g['n']:4}x  {g['shown']}  [{g['register']}]{'  (card)' if g['pinned'] else ''}\n{'':26}{g['text']}")
                for x in g["sentences"]:
                    print(f"{'':26}" + "".join(f"[{t}]" if on else t for t, on in x["pieces"]))
            print(f"{len(rows)} patterns." if rows else "None of the listed patterns was found in this source.")
    elif a.cmd == "grammar-dict":
        if a.path:
            try:
                title, n = grammardict.add(a.path)
            except (ValueError, OSError) as e:
                raise SystemExit(f"{a.path}: {e}") from None
            print(f"Added {title}: {n} entries.")
        if a.remove:
            print(f"Removed {a.remove}." if grammardict.remove(a.remove) else f"There is no grammar dictionary called {a.remove}.")
        with db.session() as con:
            for head in a.adopt:
                pid = grammardict.adopt(head)
                print(f"{head}: on your list as {pid}." if pid else f"{head}: not a headword of your grammar dictionaries.")
            for pid in a.drop:
                patterns.pin(con, pid, False)
                print(f"{pid}: off your list." if grammardict.drop(pid) else f"{pid}: not on your list.")
            if a.adopt or a.drop:
                patterns.scan(con)
                analyze.rebuild_cards(con)
            linked = grammardict.links()
            for d in grammardict.loaded():
                print(f"{d['title']}: {len(d['entries'])} entries" + (f" ({d['revision']})" if d["revision"] else ""))
            if not grammardict.loaded():
                print("No grammar dictionary yet. Add one made for Yomitan: sumitsubo grammar-dict FILE.zip")
            else:
                print(f"{len(linked)} of the {len(patterns.grammar())} patterns on the list have an entry in them.")
            if a.candidates:
                for e in grammardict.candidates(con, 60):
                    print(f"  {e['head']:16} {e['n']:5}x  {e['meaning'][:70]}   [{e['title']}]")
    elif a.cmd == "phrases":
        with db.session() as con:
            analyze.rebuild_cards(con) if patterns.scan(con) else None
            for pid, on in [(p, True) for p in a.say] + [(p, False) for p in a.off]:
                if pid not in patterns.phrases():
                    raise SystemExit(f"There is no phrase {pid}. The ids are in the first column of the list.")
                item = patterns.phrase_item(con, pid, create=on)
                if item:
                    say.mark(con, item, on)
            if a.say or a.off:
                analyze.rebuild_cards(con)
            for j in patterns.phrase_list(con):
                print(f"{j['name']}: {j['prompt']}")
                for p in j["phrases"]:
                    print(f"  {p['id']:24} {(str(p['n']) + 'x') if p['n'] else '':>5}  {p['shown']}{'   (to say)' if p['said'] else ''}")
    elif a.cmd == "families":
        with db.session() as con:
            rows, total = families.listing(con, 40 if not a.block else 10**6, 0, a.block)
            for f in rows:
                print(f"{f['label']}  {f['n']}  " + " ".join(m["lemma"] for m in f["members"][:12 if not a.block else 10**6]))
            print(f"{total} families." if not a.block else "" if rows else "No family with that block or word.")
    elif a.cmd == "contrast":
        from . import contrast  # noqa: PLC0415
        with db.session() as con:
            for c in contrast.listing(con):
                print(f"{c['kind_label']:28s} " + ("  ".join(f"{m['lemma']}({m['reading']})" for m in c["members"])))
    elif a.cmd == "glossary":
        n = dictdata.add_glossary(a.file)
        with db.session() as con:
            changed = analyze.apply_glossary(con)
        print(f"Loaded {n} terms; {changed} words you already have took their meaning. Read a source again to find terms that were not words before.")
    elif a.cmd == "frequency":
        try:
            f = frequency.install(a.file, a.refresh)
        except Exception as e:  # noqa: BLE001
            print(f"Could not load a frequency list: {e}\nDownload the Global CSV from https://jiten.moe/frequency-dictionaries "
                  "in a browser and run: sumitsubo frequency FILE")
            return 1
        with db.session() as con:
            changed = analyze.refresh_frequency(con, dictdata.Dictionary())
        print(f"Loaded {f['ranks']} frequency ranks ({f['name']}); updated {changed} words already collected.")
    elif a.cmd == "import":
        try:
            b = (imports.read_renshuu(a.renshuu_key, sentences=a.renshuu_sentences) if a.renshuu_key else imports.read_ankiconnect() if a.anki_running
                 else imports.read_file(a.file) if a.file else None)
            if b is None:
                print("Give a file, --renshuu-key KEY or --anki-running.")
                return 1
            with db.session() as con:
                bid = imports.save_batch(con, b)
                p = imports.preview(con, bid)
                imports.configure(con, bid, modes={d: a.take for d in p["decks"]})
                for deck, d in sorted(p["decks"].items()):
                    print(f"  {deck}: {d['mature']} mature, {d['young']} young or learning, {d['new']} not started, "
                          f"{d['unusable']} without a single word, {d['history']} with review history")
                t = imports.apply(con, dictdata.Dictionary(gloss_dict=db.setting(con, "gloss_dict")), bid)
        except Exception as e:  # noqa: BLE001
            print(f"Could not import: {e}")
            return 1
        print(f"Imported ({a.take}): progress of {t['studied']} words ({t['mature']} mature) with {t['reviews']} past reviews; "
              f"{t['added']} cards brought in, {t['left_out']} left out, {t['not_found']} not in the dictionary.")
    elif a.cmd == "level":
        with db.session() as con:
            analyze.apply_level(con, a.n)
            made = analyze.rebuild_cards(con)
            ingest.cut_clips(con)
        print(f"Level set to {'N' + str(a.n) if a.n else 'nothing assumed'}. Items it covers are in review with a long interval; cards added: {made}")


if __name__ == "__main__":
    raise SystemExit(main())
