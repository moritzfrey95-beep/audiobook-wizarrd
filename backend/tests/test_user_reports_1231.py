"""Meldungen vom 30./31.12.: Serie trotz leerer Audible-Hülle (#66), Toplisten (#56), Einzelbücher unter «Fehlend» (#64),
nochmals suchen (#62), einzelnes Buch entfernen (#63), dazu Papierkorb, Autorenserien und belegte Datenbank."""
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

from abw import abs as abs_mod
from abw import api, audible, cleanup, config, db, integrity, library, search, series_remove, titles


@pytest.fixture
def c():
    db.init()
    c = db.conn()
    for t in ("download", "convert_job", "user_progress", "book", "edition", "series", "watchlist", "author_catalog", "author_auto", "integrity"):
        c.execute(f"DELETE FROM {t}")
    return c


def _req():
    uid = db.conn().execute("SELECT id FROM user LIMIT 1").fetchone()
    return SimpleNamespace(state=SimpleNamespace(user={"id": uid["id"] if uid else 1, "role": "admin"}))


# ---------- #66 ----------

def test_empty_shell_from_audible_falls_back_to_title_and_author(monkeypatch):
    asked = []

    def get(lang, path, **p):
        if path == "/1.0/catalog/products":
            asked.append(p["title"])
            return {"products": [{"asin": "B00S8FDCTK", "title": "Fear the Sky", "language": "english", "authors": [{"name": "Stephen Moss"}],
                                  "series": [{"asin": "SERIE", "title": "The Fear Saga", "sequence": "1"}]}]}
        return {"product": {"asin": path[-10:], "asset_details": [], "is_vvab": False}}
    monkeypatch.setattr(audible, "_get", get)
    books = [{"asin": "B00U06Z7FW", "title": "Fear the Sky: The Fear Saga, Book 1", "author": "Stephen Moss"}]
    assert audible.find_series_asin("en", "The Fear Saga", books) == ("SERIE", None)
    assert asked == ["Fear the Sky"]


def test_known_standalone_book_is_not_searched_again(monkeypatch):
    def get(lang, path, **p):
        assert path != "/1.0/catalog/products"
        return {"product": {"asin": "B000000001", "title": "Allein"}}
    monkeypatch.setattr(audible, "_get", get)
    assert audible.find_series_asin("en", "Allein", [{"asin": "B000000001", "title": "Allein", "author": "A"}]) == (None, "single")


# ---------- #56 ----------

def test_bare_title_drops_series_in_front_and_behind():
    assert titles.bare("Dungeon Crawler Carl, Book 2 - Carl's Doomsday Scenario") == "Carl's Doomsday Scenario"
    assert titles.bare("Fear the Sky: The Fear Saga, Book 1") == "Fear the Sky"
    assert titles.bare("Dragon Heart: Dragon Heart, Book 2") == "Dragon Heart: Dragon Heart, Book 2"
    assert titles.bare("Overlord, Vol. 5") == "Overlord, Vol. 5"


def _series(c, name="Serie", asin="SERIE00001", lang="en"):
    sid = c.execute("INSERT INTO series(name, norm) VALUES(?,?)", (name, db.norm(name))).lastrowid
    return sid, c.execute("INSERT INTO edition(series_id, lang, name, norm, audible_asin, link_source) VALUES(?,?,?,?,?,'abs')",
                          (sid, lang, name, db.norm(name), asin)).lastrowid


def test_same_volume_of_the_same_series_counts_as_owned(c):
    _, eid = _series(c)
    c.execute("INSERT INTO book(edition_id, lang, title, author, sequence, seq, owned)"
              " VALUES(?,'en','Harry Potter and the Philosophers Stone','J.K. Rowling','1',1,1)", (eid,))
    item = {"asin": "X", "lang": "en", "title": "Harry Potter and the Sorcerer's Stone, Book 1", "author": "J.K. Rowling",
            "series_asin": "SERIE00001", "sequence": "1"}
    drama = {**item, "title": "Stone [Dramatized Adaptation]", "series_asin": "ANDERE", "sequence": None,
             "series_all": '[["ANDERE", "Verse", null], ["SERIE00001", "Serie", "1"]]'}
    got = api._annotate([item, drama, {**item, "sequence": "2"}, {**item, "sequence": "1-3"}, {**item, "lang": "de"}])
    assert [(i["in_library"], i["other_version"]) for i in got] == [(True, False), (True, True), (False, False), (False, False), (False, False)]


# ---------- #64 ----------

def test_added_standalone_book_is_listed_as_missing(c):
    c.execute("INSERT INTO book(lang, title, author, asin, owned, wanted) VALUES('en','The Witch','Freida McFadden','W1',0,'2026-12-30')")
    got = api.missing(_req())
    assert [(b["title"], b["series_id"], b["single"], b["group"]) for b in got] == [("The Witch", None, db.norm("Freida McFadden"), "monitored")]


def test_singles_do_not_count_ignored_or_doubled_books(c):
    add = "INSERT INTO book(lang, title, author, asin, owned, wanted, ignored, runtime_min) VALUES('en',?,'R S',?,?,'2026-12-30',?,?)"
    c.execute(add, ("The 5 AM Club", "A1", 1, None, 688))
    c.execute(add, ("The 5am Club", "A2", 0, None, 688))
    c.execute(add, ("Anderes", "A3", 0, "2026-12-30", 300))
    g = next(iter(api.single_groups(with_books=True).values()))
    assert (g["owned"], g["total"], g["langs"][0]["total"], len(g["books"])) == (1, 1, 1, 2)


def test_switched_off_source_is_not_active(monkeypatch):
    monkeypatch.setattr(search.usenet, "configured", lambda: True)
    monkeypatch.setattr(config, "SOURCES_OFF", ["usenet"], raising=False)
    s = next(x for x in search.sources_view() if x["key"] == "usenet")
    assert s["off"] and not s["active"]


# ---------- #62 ----------

def test_owned_book_can_be_loaded_again_by_hand_but_is_never_replaced_automatically(c, monkeypatch):
    from abw import preflight, space
    bid = c.execute("INSERT INTO book(lang, title, author, asin, owned, rel_path) VALUES('en','Buch','Autor','B1',1,'A/B')").lastrowid
    rel = {"guid": "g1", "title": "Autor - Buch", "source": "usenet"}
    with pytest.raises(ValueError, match="schon im Bestand"):
        search.grab(bid, rel)
    monkeypatch.setattr(space, "check", lambda: None)
    monkeypatch.setattr(search, "ensure_release", lambda *a: None)
    monkeypatch.setattr(search.usenet, "fetch_nzb", lambda g: b"")
    monkeypatch.setattr(preflight, "nzb_files", lambda n: [])
    monkeypatch.setattr(preflight, "before_start", lambda *a: None)
    monkeypatch.setattr(search.usenet, "submit", lambda *a: "nzo")
    did = search.grab(bid, rel, by_hand=True)
    assert c.execute("SELECT replaces FROM download WHERE id=?", (did,)).fetchone()[0] == 2
    c.execute("UPDATE download SET state='review', checks='[]' WHERE id=?", (did,))
    monkeypatch.setattr(db, "setting", lambda k: "1")
    monkeypatch.setattr(search, "clear_upgrade", lambda *a: True)
    monkeypatch.setattr(search, "replace_download", lambda i: pytest.fail("automatisch ersetzt"))
    assert search.auto_file() == 0


# ---------- #63 ----------

@pytest.fixture
def lib(c, tmp_path, monkeypatch):
    root = tmp_path / "lib"
    gone = []
    http = SimpleNamespace(delete=lambda p: gone.append(p) or SimpleNamespace(status_code=200))
    client = type("C", (), {"__enter__": lambda s: http, "__exit__": lambda s, *a: False})
    monkeypatch.setattr(config, "LIBRARY_ROOT", {"en": root, "de": root})
    monkeypatch.setattr(config, "LIBRARY_TRASH", tmp_path / "trash")
    monkeypatch.setattr(config, "IMPORT_ENABLED", True)
    monkeypatch.setattr(abs_mod, "_client", lambda: client())

    def own(eid, rel, asin="B1"):
        (root / rel).mkdir(parents=True)
        (root / rel / "a.mp3").write_bytes(b"x")
        return c.execute("INSERT INTO book(edition_id, lang, title, asin, sequence, owned, rel_path, abs_item_id, epub) VALUES(?,'en',?,?,'1',1,?,?,1)",
                         (eid, rel, asin, rel, f"item-{asin}")).lastrowid
    return SimpleNamespace(root=root, trash=tmp_path / "trash", own=own, gone=gone)


@pytest.mark.parametrize("ignore", [False, True])
def test_volume_goes_to_the_trash_and_stays_as_missing_or_ignored(c, lib, ignore):
    _, eid = _series(c)
    bid = lib.own(eid, "Autor/Band 1")
    plan = api.book_trash_plan(bid)
    assert plan["folder"] == "Autor/Band 1" and plan["volume"] and not plan["problems"]
    assert api.book_trash(bid, api.BookTrash(ignore=ignore)) == {"ok": True, "abs_failed": 0}
    assert not (lib.root / "Autor/Band 1").exists() and list(lib.trash.rglob("a.mp3")) and lib.gone == ["/api/items/item-B1"]
    b = c.execute("SELECT owned, rel_path, abs_item_id, epub, ignored FROM book WHERE id=?", (bid,)).fetchone()
    assert tuple(b)[:4] == (0, None, None, 0) and bool(b["ignored"]) is ignore
    abs_mod.cleanup(c)  # der nächste Abgleich darf die Serie nicht mitnehmen
    e = c.execute("SELECT monitored FROM edition WHERE id=?", (eid,)).fetchone()
    assert e["monitored"] == (None if ignore else 1)


def test_standalone_book_disappears_and_shared_folder_stays(c, lib):
    bid = lib.own(None, "Autor/Allein")
    assert api.book_trash(bid, api.BookTrash())["ok"]
    assert not c.execute("SELECT 1 FROM book WHERE id=?", (bid,)).fetchone()
    shared = lib.own(None, "Autor/Beide", "B2")
    c.execute("INSERT INTO book(lang, title, owned, rel_path) VALUES('en','Zweites',1,'Autor/Beide/Teil 2')")
    with pytest.raises(ValueError, match="Im selben Ordner"):
        series_remove.remove_book(shared)
    assert (lib.root / "Autor/Beide/a.mp3").exists()


# ---------- Betrieb ----------

def test_trash_shared_by_two_plugins_is_listed_and_purged_once(tmp_path, monkeypatch):
    root = tmp_path / "http"
    old = root / cleanup.TRASH / "2020-01-01" / "abw-1-aa"
    old.mkdir(parents=True)
    (old / "a").write_bytes(b"123")
    for name in ("USENET_COMPLETE_ROOT", "TORRENT_COMPLETE_ROOT", "MANUAL_STAGING_ROOT"):
        monkeypatch.setattr(config, name, tmp_path / name)
    monkeypatch.setattr(cleanup.plugins, "sources", lambda: [SimpleNamespace(root=root), SimpleNamespace(root=root)])
    monkeypatch.setattr("abw.manual.entry_root", lambda: None)
    assert len(cleanup.trash()) == 1
    assert cleanup.purge(3) == {"removed": 1, "bytes": 3} and not old.exists()


def test_series_in_the_catalog_of_two_authors_is_added_once(c, monkeypatch):
    for a in ("Anna Eins", "Bert Zwei"):
        c.execute("INSERT INTO author_catalog(author_norm, lang, series_asin, series_title, book_count, fetched_at) VALUES(?,'en','GEMEINSAM1','Kurzgeschichten',3,'2026-12-31')",
                  (db.norm(a),))
        bid = c.execute("INSERT INTO book(lang, title, author, owned) VALUES('en',?,?,1)", (a, a)).lastrowid
        c.execute("INSERT INTO user_progress(user_id, book_id, progress, finished) VALUES(1,?,1,1)", (bid,))
    monkeypatch.setattr(library.db, "setting", lambda k: "1" if k == "auto_author_series" else "0")
    monkeypatch.setattr(library, "process", lambda asin: {})
    monkeypatch.setattr(audible, "auto_link", lambda: 0)
    assert library.finished_authors().startswith("1 von 2 ")
    assert c.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 1


def test_integrity_run_survives_a_locked_database(monkeypatch, tmp_path):
    class Locked:
        def execute(self, sql, args=()):
            if sql.startswith("UPDATE integrity"):
                raise sqlite3.OperationalError("database is locked")
            return SimpleNamespace(fetchall=lambda: [{"id": 1, "sig": "s", "title": "T"}])
    monkeypatch.setattr(integrity.db, "conn", lambda: Locked())
    monkeypatch.setattr(integrity.db, "setting", lambda k: "1")
    monkeypatch.setattr(integrity, "in_window", lambda now=None: True)
    monkeypatch.setattr(integrity, "folder_of", lambda b: tmp_path)
    monkeypatch.setattr(integrity.verify, "audio_files", lambda f: ["a"])
    monkeypatch.setattr(integrity, "signature", lambda f: "s")
    monkeypatch.setattr(integrity, "stats", lambda: {"checked": 1, "total": 1})
    assert integrity.auto().startswith("0 Bücher gelesen")


def test_broken_read_from_audiobookshelf_is_repeated_but_changes_are_not(monkeypatch):
    calls = []

    def handle(self, request):
        calls.append(request.method)
        if len(calls) < 3:
            raise httpx.ReadError("reset")
        return httpx.Response(200, json={"ok": True}, request=request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(abs_mod.time, "sleep", lambda s: None)
    http = httpx.Client(transport=abs_mod._Transport(), base_url="http://abs")
    assert http.get("/x").json() == {"ok": True} and calls == ["GET"] * 3
    calls.clear()
    with pytest.raises(httpx.ReadError):
        http.post("/x")
    assert calls == ["POST"]


@pytest.mark.parametrize("errors, days, tries", [(["AudioBookBay: keine Antwort"], 1, 3), ([search.NO_USENET], 7, 4), ([], 7, 4)])
def test_failed_source_does_not_lengthen_the_wait(c, monkeypatch, errors, days, tries):
    from datetime import datetime

    from abw import space
    bid = c.execute("INSERT INTO book(lang, title, author, asin, owned, wanted) VALUES('en','Buch','Autor','B1',0,'2026-12-30')").lastrowid
    c.execute("DELETE FROM book_search")
    c.execute("INSERT INTO book_search(book_id, attempts, last_search, next_search, last_result) VALUES(?,3,'2026-12-01','2026-12-02','none')", (bid,))
    monkeypatch.setattr(db, "setting", lambda k: "5" if k == "auto_batch" else "1")
    monkeypatch.setattr(search, "can_start", lambda: True)
    monkeypatch.setattr(space, "check", lambda: None)
    monkeypatch.setattr(search, "WAIT_DAYS", [1, 2, 3, 7, 7])
    monkeypatch.setattr(search, "guided", lambda *a, **k: {"results": [{"title": "Anderes"}], "errors": errors, "paused": []})
    monkeypatch.setattr(search, "open_unsure", lambda r: 0)
    monkeypatch.setattr(search, "best_sure", lambda r: None)
    search.auto_run()
    q = c.execute("SELECT * FROM book_search WHERE book_id=?", (bid,)).fetchone()
    wait = datetime.fromisoformat(q["next_search"]) - datetime.fromisoformat(q["last_search"])
    assert (round(wait.total_seconds() / 86400), q["attempts"], q["last_result"]) == (days, tries, "none")
