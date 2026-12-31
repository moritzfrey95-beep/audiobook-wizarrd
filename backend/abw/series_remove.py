"""Serie samt Büchern entfernen, je Sprache wählbar.

Buchordner wandern in den Papierkorb der Bibliothek (nur umbenennen, gelöscht wird nichts), der Eintrag in
Audiobookshelf wird ausgetragen (ohne Dateien), danach verschwinden die Bände aus ABW. Ordner, in denen auch ein Buch
liegt, das bleibt, werden nicht angerührt. Die Automatik nimmt die entfernte Serie nicht wieder auf.
"""
import os
from datetime import datetime, timezone

from . import abs as abs_mod
from . import config, convert, db, libraries

BUSY = ("queued", "downloading", "arrived", "verified", "review", "imported")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _folder(b):
    """Ordner (oder Einzeldatei) des Buchs, nur wenn er echt unterhalb seiner Bibliothek liegt."""
    if not b["rel_path"]:
        return None
    root = libraries.root(b)
    path = root / b["rel_path"]
    if not path.resolve().is_relative_to(root.resolve()) or path.resolve() == root.resolve():
        return None
    return path


def _kept_reasons(c, owned: list[dict], ids: set[int]) -> dict[int, str]:
    """Bände, deren Ordner liegen bleiben muss: ein Buch, das nicht entfernt wird, liegt im selben Ordner oder darin."""
    others = [dict(r) for r in c.execute("SELECT id, lang, title, rel_path, abs_item_id FROM book WHERE owned=1 AND rel_path IS NOT NULL")
              if r["id"] not in ids]
    # Nur Pfade vergleichen: jeden der oft Tausenden Ordner auf dem Datenträger aufzulösen dauert über ein Netzlaufwerk lange
    taken = [(o, f"{libraries.root(o) / o['rel_path']}/") for o in others]
    out = {}
    for b in owned:
        path = _folder(b)
        if path is None:
            out[b["id"]] = "Ordner unbekannt"
            continue
        own = f"{path}/"
        hit = next((o for o, p in taken if p.startswith(own) or own.startswith(p)), None)
        if hit:
            out[b["id"]] = f"Im selben Ordner liegt «{hit['title']}»"
    return out


def plan(sid: int, langs: list[str] | None = None) -> dict:
    """Was würde entfernt? Ändert nichts."""
    c = db.conn()
    series = c.execute("SELECT id, name FROM series WHERE id=?", (sid,)).fetchone()
    if not series:
        raise LookupError("Serie nicht gefunden")
    editions = [dict(r) for r in c.execute("SELECT id, lang, name, audible_asin FROM edition WHERE series_id=?", (sid,))]
    chosen = [e for e in editions if langs is None or e["lang"] in langs]
    eids = [e["id"] for e in chosen]
    books = [dict(r) for r in c.execute(
        f"SELECT id, edition_id, lang, title, sequence, owned, size, rel_path, abs_item_id FROM book WHERE edition_id IN ({_marks(eids)})"
        " ORDER BY lang, CAST(sequence AS REAL), title", eids)]
    ids = {b["id"] for b in books}
    owned = [b for b in books if b["owned"]]
    kept = _kept_reasons(c, owned, ids)
    for b in books:
        b["keep_reason"] = kept.get(b["id"])
    problems = []
    if ids and c.execute(f"SELECT 1 FROM download WHERE book_id IN ({_marks(ids)}) AND state IN ({_marks(BUSY)})", [*ids, *BUSY]).fetchone():
        problems.append("Für diese Serie läuft noch ein Download")
    if convert.progress_now.get("book_id") in ids:
        problems.append("Ein Buch dieser Serie wird gerade umgewandelt")
    if owned and not config.IMPORT_ENABLED:
        problems.append("Die Ablage ist nicht freigeschaltet, ABW darf keine Ordner verschieben")
    summary = []
    for lang in sorted({e["lang"] for e in editions}):
        mine = [dict(r) for r in c.execute("SELECT b.owned, b.size FROM book b JOIN edition e ON e.id=b.edition_id WHERE e.series_id=? AND e.lang=?", (sid, lang))]
        summary.append({"lang": lang, "books": len(mine), "owned": sum(1 for r in mine if r["owned"]),
                        "bytes": sum(r["size"] or 0 for r in mine if r["owned"])})
    return {"name": series["name"], "languages": summary, "editions": chosen, "books": books, "problems": problems}


def _move(b) -> None:
    """Ordner in den Papierkorb. Fehlt er schon, ist nichts zu tun."""
    path = _folder(b)
    if not path.exists():
        if not libraries.root(b).is_dir():
            raise OSError("Die Bibliothek ist nicht erreichbar")
        return
    now = datetime.now()
    bin_dir = libraries.trash_root(b) / now.strftime("%Y-%m-%d") / b["lang"] / b["rel_path"]
    if bin_dir.exists():
        bin_dir = bin_dir.with_name(f"{bin_dir.name}-{now:%H%M%S-%f}")
    bin_dir.parent.mkdir(parents=True, exist_ok=True)
    os.rename(path, bin_dir)


def _drop_items(items: list[str]) -> int:
    """Einträge in Audiobookshelf austragen (ohne Dateien). Liefert, wie viele nicht gingen."""
    failed = 0
    if items:
        try:
            with abs_mod._client() as http:
                for item in items:
                    failed += http.delete(f"/api/items/{item}").status_code not in (200, 404)
        except Exception:  # noqa: BLE001 - die Ordner sind schon verschoben, ABW räumt trotzdem auf
            failed = len(items)
    return failed


def remove(sid: int, langs: list[str] | None = None) -> dict:
    p = plan(sid, langs)
    if p["problems"]:
        raise ValueError("; ".join(p["problems"]))
    if not p["editions"]:
        raise ValueError("Keine Sprache gewählt")
    kept = {b["id"]: b["keep_reason"] for b in p["books"] if b["keep_reason"]}
    moved, gone_items = 0, []
    for b in p["books"]:
        if not b["owned"] or b["id"] in kept:
            continue
        try:
            _move(b)
        except OSError:
            kept[b["id"]] = "Ordner liess sich nicht verschieben"
            continue
        moved += 1
        if b["abs_item_id"]:
            gone_items.append(b["abs_item_id"])
    # Erst austragen, dann aus ABW entfernen: sonst holt der nächste Abgleich die Bücher zurück
    abs_failed = _drop_items(gone_items)
    _forget(sid, p, set(kept))
    return {"ok": True, "moved": moved, "abs_failed": abs_failed,
            "kept": [{"title": b["title"], "reason": kept[b["id"]]} for b in p["books"] if b["id"] in kept]}


def _forget(sid: int, p: dict, kept: set[int]) -> None:
    c = db.conn()
    ids = [b["id"] for b in p["books"] if b["id"] not in kept]
    held = {b["edition_id"] for b in p["books"] if b["id"] in kept}  # Fassung bleibt, wird aber nicht mehr überwacht
    eids = [e["id"] for e in p["editions"] if e["id"] not in held]
    b_in, e_in = _marks(ids), _marks(eids)
    c.execute("BEGIN IMMEDIATE")
    try:
        # Automatik «Serien des Autors» soll die Serie nicht wieder anlegen
        for e in p["editions"]:
            if e["audible_asin"]:
                c.execute("INSERT OR IGNORE INTO author_auto(lang, series_asin, author_norm, created) VALUES(?,?,'',?)", (e["lang"], e["audible_asin"], _now()))
                c.execute("DELETE FROM watchlist WHERE asin=? AND lang=?", (e["audible_asin"], e["lang"]))
        for e in held:
            c.execute("UPDATE edition SET monitored=0 WHERE id=?", (e,))
        for table in ("toread", "playlist_item", "toread_rec"):
            c.execute(f"DELETE FROM {table} WHERE (kind='edition' AND ref_id IN ({e_in})) OR (kind='book' AND ref_id IN ({b_in}))", eids + ids)
        for table in ("toread_dismiss", "toread_skip", "edition_alias"):
            c.execute(f"DELETE FROM {table} WHERE edition_id IN ({e_in})", eids)
        for table in ("book_search", "ebook_job", "user_progress", "convert_job", "integrity", "libsplit_job"):
            c.execute(f"DELETE FROM {table} WHERE book_id IN ({b_in})", ids)
        c.execute(f"DELETE FROM book WHERE id IN ({b_in})", ids)
        c.execute(f"DELETE FROM edition WHERE id IN ({e_in})", eids)
        if not c.execute("SELECT 1 FROM edition WHERE series_id=?", (sid,)).fetchone():
            for table in ("follow", "follow_mute"):
                c.execute(f"DELETE FROM {table} WHERE kind='series' AND key=?", (str(sid),))
            c.execute("DELETE FROM watchlist WHERE series_id=?", (sid,))
            c.execute("DELETE FROM series WHERE id=?", (sid,))
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise


def book_plan(book_id: int) -> dict:
    """Ein einzelnes vorhandenes Buch entfernen: was geschähe? Ändert nichts."""
    c = db.conn()
    b = c.execute("SELECT b.*, e.audible_asin series_asin FROM book b LEFT JOIN edition e ON e.id=b.edition_id WHERE b.id=? AND b.owned=1", (book_id,)).fetchone()
    if not b:
        raise LookupError("Buch nicht gefunden")
    b = dict(b)
    problems = []
    if c.execute(f"SELECT 1 FROM download WHERE book_id=? AND state IN ({_marks(BUSY)})", (book_id, *BUSY)).fetchone():
        problems.append("Für dieses Buch läuft gerade ein Download")
    if convert.progress_now.get("book_id") == book_id:
        problems.append("Dieses Buch wird gerade umgewandelt")
    if not config.IMPORT_ENABLED:
        problems.append("Die Ablage ist nicht freigeschaltet, ABW darf keine Ordner verschieben")
    if why := _kept_reasons(c, [b], {book_id}).get(book_id):
        problems.append(why)
    # Nur was Audible in dieser Serie führt, lässt sich danach als fehlend zeigen oder ignorieren
    return {"book": b, "title": b["title"], "folder": b["rel_path"], "size": b["size"], "problems": problems,
            "volume": bool(b["edition_id"] and b["series_asin"] and b["asin"])}


def remove_book(book_id: int, ignore: bool = False) -> dict:
    """Ordner in den Papierkorb, in Audiobookshelf austragen. Ein Band einer Serie gilt danach als fehlend oder ignoriert,
    ein Einzelbuch verschwindet aus ABW."""
    p = book_plan(book_id)
    if p["problems"]:
        raise ValueError("; ".join(p["problems"]))
    b = p["book"]
    try:
        _move(b)
    except OSError as exc:
        raise ValueError("Ordner liess sich nicht verschieben") from exc
    failed = _drop_items([b["abs_item_id"]] if b["abs_item_id"] else [])
    c = db.conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        for table in ("integrity", "convert_job", "libsplit_job", "user_progress", "book_search", "book_result"):
            c.execute(f"DELETE FROM {table} WHERE book_id=?", (book_id,))
        if p["volume"]:
            c.execute("UPDATE book SET owned=0, abs_item_id=NULL, rel_path=NULL, size=NULL, num_files=NULL, progress=NULL, finished=0, epub=0,"
                      " ignored=? WHERE id=?", (_now() if ignore else None, book_id))
            # War es der letzte Band im Bestand, nähme der nächste Abgleich die ganze Fassung mit; fehlend heisst ausserdem: wird gesucht
            c.execute("UPDATE edition SET link_source='added' WHERE id=? AND link_source='abs' AND NOT EXISTS"
                      " (SELECT 1 FROM book WHERE edition_id=edition.id AND owned=1)", (b["edition_id"],))
            if not ignore:
                c.execute("UPDATE edition SET monitored=1 WHERE id=? AND monitored IS NULL", (b["edition_id"],))
        else:
            c.execute("DELETE FROM watchlist WHERE book_id=? AND kind!='series'", (book_id,))
            for table in ("toread", "playlist_item", "toread_rec"):
                c.execute(f"DELETE FROM {table} WHERE kind='book' AND ref_id=?", (book_id,))
            for table in ("ebook_job", "ebook_search", "book_reject", "book_hide"):
                c.execute(f"DELETE FROM {table} WHERE book_id=?", (book_id,))
            c.execute("DELETE FROM book WHERE id=?", (book_id,))
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise
    return {"ok": True, "abs_failed": failed}
