"""Pruefseite und Schnittstelle, gedacht nur fuer das Heimnetz"""
import io
import json
import os
import random
import re
import signal
import subprocess
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import arbeit
import lager
import ablage
import protokoll
import update
from jellyfin import Fehler, Jellyfin

BILDER = os.path.join(lager.ORDNER, 'bilder')
KENNUNG = re.compile(r'^[0-9a-fA-F-]{32,36}$')
zugleich = threading.Semaphore(2)
ANSCHAUEN = "urteil='' AND ((ein_von IS NULL AND sicher!='sicher') OR sicher='wacklig')"
wissen = {'zeit': 0, 'version': '', 'skipper': ''}


def stand():
    serien, alle = {}, {tuple(x) for x in arbeit.liste_alle()}
    for r in lager.lies('''SELECT f.serie, f.sname, f.staffel, COUNT(*) n, SUM(f.stand!='' AND f.fehler='') fertig, SUM(f.dauer>0) erg, SUM(f.fehler!='') fehler,
            (SELECT COUNT(*) FROM zeit z JOIN folge g ON g.id=z.id WHERE g.serie=f.serie AND g.staffel=f.staffel AND z.ein_von IS NOT NULL) ein
            FROM folge f GROUP BY f.serie, f.staffel ORDER BY f.sname COLLATE NOCASE, f.staffel'''):
        serien.setdefault(r['serie'], {'id': r['serie'], 'name': r['sname'], 'staffeln': []})['staffeln'].append(
            {k: r[k] for k in ('staffel', 'n', 'fertig', 'erg', 'fehler', 'ein')})
    if lager.wert('schluessel') and time.time() - wissen['zeit'] > 300:
        wissen['zeit'] = time.time()
        try:
            j = arbeit.jelly()
            wissen.update(version=j.version(), skipper=j.skipper())
        except Fehler:
            wissen.update(version='', skipper='')
    return {'programm': update.VERSION, 'update': update.verfuegbar(), 'updatetext': update.fund['text'], 'misslungen': update.misslungen(),
            'schluessel': bool(lager.wert('schluessel')), 'adresse': lager.wert('adresse', os.environ.get('JELLYFIN', '')),
            'version': wissen['version'], 'skipper': wissen['skipper'], 'lage': dict(arbeit.lage, wartend=len(arbeit.auftraege), folge=sum(arbeit.erkennung.anteile()), folgen=arbeit.erkennung.anteile()),
            'alle': len(alle), 'alleoffen': sum(1 for r in lager.lies("SELECT serie, staffel FROM folge WHERE stand=''") if (r['serie'], r['staffel']) in alle),
            'pause': lager.wert('pause') == '1', 'sofort': lager.wert('sofort') == '1', 'durch': lager.wert('durch') == '1', 'anschauen': {r['art']: r['n'] for r in lager.lies('SELECT art, COUNT(*) n FROM zeit WHERE ' + ANSCHAUEN + ' GROUP BY art')},
            'nachts': lager.wert('nachts') == '1', 'ab': lager.wert('ab', '1'),
            'bisuhr': lager.wert('bisuhr', '7'), 'serien': list(serien.values())}


def zeilen(wo, *a):
    out = lager.lies('''SELECT f.id, f.sname, f.staffel, f.nr, f.titel, f.dauer, f.fehler, f.stand!='' gemessen, b.zeiten bisher FROM folge f
                        LEFT JOIN bisher b ON b.id=f.id WHERE ''' + wo + ' ORDER BY f.sname, f.staffel, f.nr', *a)
    for r in out:
        r['bisher'] = json.loads(r['bisher'] or '{}')
        r['zeiten'] = {z['art']: z for z in lager.lies('SELECT art,von,bis,sicher,grund,urteil,ein_von,ein_bis,vorher,wir FROM zeit WHERE id=?', r['id'])}
        r['jf'] = arbeit.von_jellyfin(r['id'], r['bisher'], r['zeiten'])
    return out


def bild(nummer, t):
    f = lager.lies('SELECT pfad FROM folge WHERE id=?', nummer)
    if not f:
        return None
    os.makedirs(BILDER, exist_ok=True)
    ziel = os.path.join(BILDER, '%s-%d.jpg' % (nummer, round(t * 10)))
    if not os.path.exists(ziel):
        alt = os.listdir(BILDER)
        if len(alt) > 3000:
            for n in alt[:1000]:
                if n.endswith('.jpg') and '.tmp' not in n:
                    os.remove(os.path.join(BILDER, n))
        with zugleich:
            tmp = ziel + '.%d.tmp.jpg' % threading.get_ident()
            try:
                subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', '%.2f' % max(0, t), '-i', f[0]['pfad'], '-frames:v', '1',
                                '-vf', 'scale=320:-2', '-q:v', '5', tmp], timeout=60, capture_output=True)
            except subprocess.TimeoutExpired:
                pass
            if not os.path.exists(tmp):
                return None
            os.replace(tmp, ziel)
    with open(ziel, 'rb') as h:
        return h.read()


def daten(nummer):
    """ZIP zum Nachsehen: Messwerte der Staffel, gefundene Zeiten und kleine Bilder vom Anfang und Schluss der Folge"""
    f = lager.lies('SELECT * FROM folge WHERE id=?', nummer)
    if not f or not f[0]['dauer']:
        raise ValueError
    f = f[0]
    aus = io.BytesIO()
    with zipfile.ZipFile(aus, 'w') as z:
        liste = zeilen('f.serie=? AND f.staffel=?', f['serie'], f['staffel'])
        z.writestr('zeiten.json', json.dumps({'folge': f['nr'], 'version': update.VERSION, 'folgen': liste}, ensure_ascii=False, indent=1))
        for x in liste:
            if os.path.exists(lager.datei(x['id']) + '.npz'):
                z.write(lager.datei(x['id']) + '.npz', 'E%03d.npz' % x['nr'])
        with zugleich:
            for name, ab, takt in (('anfang', 0, 4), ('schluss', max(0, f['dauer'] - 360), 3)):
                r = subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-ss', '%.2f' % ab, '-t', '%d' % (takt * 120), '-i', f['pfad'], '-frames:v', '1',
                                    '-vf', 'fps=1/%d,scale=192:-2,tile=10x12' % takt, '-q:v', '4', '-f', 'mjpeg', 'pipe:1'], timeout=180, capture_output=True)
                if r.stdout:
                    z.writestr('%s-ab%d-alle%ds.jpg' % (name, ab, takt), r.stdout)
    name = re.sub(r'[^A-Za-z0-9]+', '-', f['sname']).strip('-')[:40] or 'Serie'
    return aus.getvalue(), 'messdaten-%s-S%02dE%02d.zip' % (name, f['staffel'], f['nr'])


class Seite(BaseHTTPRequestHandler):
    server_version = 'Erkennung'

    def log_message(self, *a):
        pass

    def aus(self, code, daten, typ='application/json; charset=utf-8', halten=False, datei=''):
        if not isinstance(daten, bytes):
            daten = json.dumps(daten).encode()
        self.send_response(code)
        self.send_header('Content-Type', typ)
        self.send_header('Content-Length', str(len(daten)))
        self.send_header('Cache-Control', 'max-age=86400' if halten else 'no-store')
        if datei:
            self.send_header('Content-Disposition', 'attachment; filename="%s"' % datei)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(daten)

    def heim(self):
        """Nur Aufrufe ueber IP oder Heimnetz-Namen, damit keine fremde Internetadresse hierher zeigen kann"""
        h = (self.headers.get('Host') or '').rsplit(':', 1)[0].lower()
        return bool(re.match(r'^[\d.]+$|^[a-z0-9-]+$|^\[[0-9a-f:]+\]$', h)) or h.endswith(('.local', '.lan', '.home', '.fritz.box', '.ts.net'))

    def do_GET(self):
        if not self.heim():
            return self.aus(403, {'fehler': 'Nicht erlaubt'})
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == '/':
                with open(os.path.join(os.path.dirname(__file__), 'seite.html'), 'rb') as f:
                    self.aus(200, f.read(), 'text/html; charset=utf-8')
            elif u.path == '/api/lebt':
                self.aus(200, str(update.VERSION).encode(), 'text/plain')
            elif u.path == '/api/protokoll':
                l = arbeit.lage
                self.aus(200, {'text': '\n'.join(protokoll.kopf(update.VERSION) + ['Jetzt: %s, %.0f %% einer Folge, %d Staffeln offen' % (
                    l['text'], sum(arbeit.erkennung.anteile()) * 100, len(arbeit.liste_alle()))] + (
                        protokoll.auffaelliges() if q.get('nur') == '1' else protokoll.vergleich() if q.get('nur') == 'jellyfin' else protokoll.ende()))})
            elif u.path == '/api/stand':
                self.aus(200, stand())
            elif u.path == '/api/staffel':
                self.aus(200, zeilen('f.serie=? AND f.staffel=?', q['serie'], int(q['staffel'])))
            elif u.path == '/api/stichprobe':
                alle = [r['id'] for r in lager.lies("SELECT DISTINCT id FROM zeit WHERE urteil=''")]
                wahl = random.sample(alle, min(10, len(alle)))
                self.aus(200, zeilen('f.id IN (%s)' % ','.join('?' * len(wahl)), *wahl) if wahl else [])
            elif u.path == '/api/anschauen':
                art = q.get('art', '')
                if 'serie' not in q:
                    r = lager.lies('SELECT f.serie, MAX(f.sname) name, COUNT(*) n FROM zeit z JOIN folge f ON f.id=z.id WHERE ' + ANSCHAUEN +
                                   ' AND z.art=? GROUP BY f.serie ORDER BY name COLLATE NOCASE', art)
                else:
                    wahl = [r['id'] for r in lager.lies('SELECT z.id FROM zeit z JOIN folge f ON f.id=z.id WHERE ' + ANSCHAUEN +
                                                        ' AND z.art=? AND f.serie=? ORDER BY f.staffel, f.nr LIMIT 100', art, q['serie'])]
                    r = zeilen('f.id IN (%s)' % ','.join('?' * len(wahl)), *wahl) if wahl else []
                    for f in r:
                        f['zeiten'] = {art: f['zeiten'][art]}
                        for k in ('bisher', 'jf'):
                            f[k] = {a: b for a, b in f[k].items() if a == art}
                self.aus(200, r)
            elif u.path == '/messdaten' and KENNUNG.match(q.get('id', '')):
                d, name = daten(q['id'])
                self.aus(200, d, 'application/zip', datei=name)
            elif u.path == '/bild' and KENNUNG.match(q.get('id', '')):
                b = bild(q['id'], float(q['t']))
                self.aus(200, b, 'image/jpeg', True) if b else self.aus(404, {})
            else:
                self.aus(404, {})
        except (KeyError, ValueError, OverflowError, subprocess.TimeoutExpired):
            self.aus(400, {'fehler': 'Ungültige Anfrage'})
        except BrokenPipeError:
            pass

    def do_POST(self):
        # Eigener Kopf: fremde Webseiten koennen ihn nicht ohne Erlaubnis mitschicken
        if self.headers.get('X-Erkennung') != '1' or not self.heim():
            return self.aus(403, {'fehler': 'Nicht erlaubt'})
        try:
            laenge = int(self.headers.get('Content-Length') or 0)
            d = json.loads(self.rfile.read(min(laenge, 20000)) or b'{}')
            self.aus(200, self.befehl(urlsplit(self.path).path, d) or {'ok': True})
        except lager.Hinweis as e:
            self.aus(400, {'fehler': str(e)})
        except (KeyError, ValueError, TypeError):
            self.aus(400, {'fehler': 'Ungültige Anfrage'})

    def befehl(self, pfad, d):
        if pfad == '/api/anmelden':
            adresse = str(d['adresse']).strip().rstrip('/')
            if not re.match(r'^https?://[^/\s]+(/[^\s]*)?$', adresse):
                raise Fehler('Die Adresse muss mit http:// beginnen')
            # Ein gespeicherter Schluessel geht nie an eine neue Adresse
            schluessel = str(d.get('schluessel') or '').strip() or (lager.wert('schluessel') if adresse == lager.wert('adresse') else '')
            if not schluessel:
                raise Fehler('Bitte den API-Schlüssel eintragen')
            j = Jellyfin(adresse, schluessel)
            version = j.version()
            lager.setze('adresse', adresse)
            lager.setze('schluessel', schluessel)
            wissen['zeit'] = 0
            arbeit.abgleich()
            return {'text': 'Verbunden mit Jellyfin %s' % version + ('' if j.skipper() else '. Intro Skipper antwortet aber nicht.')}
        if pfad == '/api/nacht':
            for k in ('nachts', 'sofort', 'durch'):
                lager.setze(k, '1' if d[k] else '0')
            for k in ('ab', 'bisuhr'):
                lager.setze(k, int(d[k]) % 24)
            arbeit.wecker.set()
        elif pfad == '/api/suche':
            update.suche(True)
            if update.fund['fehler']:
                raise lager.Hinweis(update.fund['fehler'])
            return {'text': 'Version %d ist verfügbar' % update.verfuegbar() if update.verfuegbar() else 'Du hast die neueste Version'}
        elif pfad == '/api/update':
            nummer = update.einspielen()
            threading.Timer(1, neustart).start()
            return {'text': 'Version %d wird gestartet, einen Moment …' % nummer}
        elif pfad == '/api/protokoll-leeren':
            protokoll.leeren()
        elif pfad == '/api/alle':
            arbeit.alle_starten()
        elif pfad == '/api/weiter':
            lager.setze('pause', '0')
            arbeit.wecker.set()
        elif pfad == '/api/abgleich':
            arbeit.abgleich()
        elif pfad == '/api/pruefen':
            a = (str(d['serie']), int(d['staffel']))
            if a not in arbeit.auftraege:
                arbeit.auftraege.append(a)
            arbeit.wecker.set()
        elif pfad == '/api/stopp':
            arbeit.stopp()
        elif pfad == '/api/urteil':
            if d['urteil'] not in ('', 'passt', 'falsch', 'keins'):
                raise ValueError
            return {'text': arbeit.urteil(str(d['id']), str(d['art']), d['urteil'], d.get('gleich') is True)}
        elif pfad == '/api/berichtigen':
            return {'text': arbeit.berichtigen(str(d['id']), str(d['art']), float(d['von']), float(d['bis']), d.get('jellyfin') is True)}
        elif pfad == '/api/eintragen':
            gut, gelassen, fraglich = arbeit.staffel_eintragen(str(d['serie']), int(d['staffel']), d.get('ersetzen') is True)
            return {'fraglich': fraglich, 'text': '%d Zeiten eingetragen' % gut + (', %d unverändert gelassen (schon richtig oder von Hand gesetzt)' % gelassen if gelassen else '')}
        elif pfad == '/api/zurueck':
            return {'text': '%d Zeiten zurückgenommen' % arbeit.zuruecknehmen(str(d['serie']), int(d['staffel']))}
        elif pfad == '/api/entfernen':
            j, nummer, art = arbeit.jelly(), str(d['id']), str(d['art'])
            if not KENNUNG.match(nummer) or art not in ('Recap', 'Intro', 'Outro'):
                raise ValueError
            for a in j.zeiten(nummer).get(art, []):
                j.entfernen(nummer, art, a[2])
            lager.bisher(nummer, j.zeiten(nummer))
        else:
            raise Fehler('Unbekannter Befehl')


def neustart(code=42, *_):
    arbeit.messung_beenden()
    os._exit(code)


def updates():
    while True:
        update.suche()
        time.sleep(600)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *a: neustart(0))
    threading.Thread(target=updates, daemon=True).start()
    lager.start()
    threading.Thread(target=arbeit.schleife, daemon=True).start()
    ablage.starten(update.VERSION)
    protokoll.schreib('Version %d gestartet' % update.VERSION)
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8098'))), Seite).serve_forever()
