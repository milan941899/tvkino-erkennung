"""Kleine Datenbank: Einstellungen, Folgen, gefundene Zeiten"""
import json
import os
import sqlite3
import threading

ORDNER = os.environ.get('ORDNER', '/config')
KARTEI = os.path.join(ORDNER, 'messungen')
SCHLOSS = threading.RLock()


class Hinweis(Exception):
    """Meldung, die auf der Seite erscheinen soll"""


def auf():
    os.makedirs(KARTEI, exist_ok=True)
    db = sqlite3.connect(os.path.join(ORDNER, 'erkennung.db'), timeout=30)
    db.row_factory = sqlite3.Row
    return db


def start():
    with auf() as db:
        db.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS wert(name TEXT PRIMARY KEY, inhalt TEXT);
        CREATE TABLE IF NOT EXISTS folge(id TEXT PRIMARY KEY, serie TEXT, sname TEXT, staffel INT, nr INT, titel TEXT, pfad TEXT,
            stand TEXT DEFAULT '', fehler TEXT DEFAULT '', dauer REAL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS fs ON folge(serie, staffel, nr);
        CREATE TABLE IF NOT EXISTS zeit(id TEXT, art TEXT, von REAL, bis REAL, sicher TEXT, grund TEXT, urteil TEXT DEFAULT '',
            ein_von REAL, ein_bis REAL, vorher TEXT, PRIMARY KEY(id, art));
        CREATE TABLE IF NOT EXISTS ueberblick(serie TEXT, staffel INT, text TEXT, auffaellig INT, PRIMARY KEY(serie, staffel));
        CREATE TABLE IF NOT EXISTS kapitel(id TEXT PRIMARY KEY, stand TEXT, namen TEXT);
        CREATE TABLE IF NOT EXISTS vergleich(serie TEXT, staffel INT, text TEXT, anders INT, PRIMARY KEY(serie, staffel));
        CREATE TABLE IF NOT EXISTS entfernt(id TEXT, art TEXT, zeiten TEXT, PRIMARY KEY(id, art));
        CREATE TABLE IF NOT EXISTS bisher(id TEXT PRIMARY KEY, zeiten TEXT);''')
        if 'neu' not in [r[1] for r in db.execute('PRAGMA table_info(folge)')]:
            db.execute('ALTER TABLE folge ADD COLUMN neu INT DEFAULT 0')
        if 'wir' not in [r[1] for r in db.execute('PRAGMA table_info(zeit)')]:
            db.execute('ALTER TABLE zeit ADD COLUMN wir TEXT')
    os.chmod(os.path.join(ORDNER, 'erkennung.db'), 0o600)


def wert(name, ersatz=''):
    with auf() as db:
        r = db.execute('SELECT inhalt FROM wert WHERE name=?', (name,)).fetchone()
    return r[0] if r else ersatz


def setze(name, inhalt):
    with SCHLOSS, auf() as db:
        db.execute('INSERT OR REPLACE INTO wert VALUES(?,?)', (name, str(inhalt)))


def lies(sql, *a):
    with auf() as db:
        return [dict(r) for r in db.execute(sql, a)]


def tu(sql, *a):
    with SCHLOSS, auf() as db:
        db.execute(sql, a)


def folgen_abgleich(items):
    with SCHLOSS, auf() as db:
        ids = set()
        bekannt = {r[0] for r in db.execute('SELECT id FROM folge')}
        for i in items:
            if not i.get('Path') or i.get('ParentIndexNumber') in (None, 0) or i.get('IndexNumber') is None or not i.get('SeriesId'):
                continue
            ids.add(i['Id'])
            db.execute('''INSERT INTO folge(id,serie,sname,staffel,nr,titel,pfad) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET serie=excluded.serie, sname=excluded.sname, staffel=excluded.staffel, nr=excluded.nr,
                titel=excluded.titel, pfad=excluded.pfad''', (i['Id'], i['SeriesId'], i.get('SeriesName') or '?', i['ParentIndexNumber'],
                                                             i['IndexNumber'], i.get('Name') or '', i['Path']))
        if bekannt:  # beim allerersten Einlesen ist nichts davon neu
            db.executemany('UPDATE folge SET neu=1 WHERE id=?', [(i,) for i in ids - bekannt])
        weg = [r[0] for r in db.execute('SELECT id FROM folge') if r[0] not in ids] if ids else []
        for w in weg:
            for t in ('folge', 'zeit', 'bisher', 'entfernt', 'kapitel'):
                db.execute('DELETE FROM %s WHERE id=?' % t, (w,))
    for w in weg:
        if os.path.exists(datei(w) + '.npz'):
            os.remove(datei(w) + '.npz')


def datei(nummer):
    return os.path.join(KARTEI, nummer)


def zeiten_merken(nummer, funde):
    """Neue Funde ablegen. Urteile und Eingetragenes bleiben, solange sich die Zeit nicht wesentlich aendert."""
    with SCHLOSS, auf() as db:
        alt = {r['art']: dict(r) for r in db.execute('SELECT * FROM zeit WHERE id=?', (nummer,))}
        for art in ('Recap', 'Intro', 'Outro'):
            f, a = funde.get(art), alt.get(art)
            if f is None:
                if a and a['ein_von'] is None and a['urteil'] not in ('passt', 'keins'):
                    db.execute('DELETE FROM zeit WHERE id=? AND art=?', (nummer, art))
                continue
            gleich = a and abs(a['von'] - f[0]) < 3 and abs(a['bis'] - f[1]) < 3
            if a and a['urteil'] in ('passt', 'keins'):
                continue  # vom Nutzer bestaetigt oder berichtigt
            db.execute('INSERT OR REPLACE INTO zeit(id,art,von,bis,sicher,grund,urteil,ein_von,ein_bis,vorher,wir) VALUES(?,?,?,?,?,?,?,?,?,?,?)', (
                nummer, art, f[0], f[1], f[2], f[3], a['urteil'] if gleich else '', a['ein_von'] if a else None,
                a['ein_bis'] if a else None, a['vorher'] if a else None, json.dumps(f[4]) if len(f) > 4 else None))


def bisher(nummer, zeiten):
    tu('INSERT OR REPLACE INTO bisher VALUES(?,?)', nummer, json.dumps(zeiten))
