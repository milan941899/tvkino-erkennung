"""Ordner 'fuer-claude': Protokoll, Uebersichten und Messdaten der auffaelligen Staffeln, damit sie sich ohne Klicken auswerten
lassen. Enthaelt keine Anmeldedaten. Wird alle paar Minuten nachgefuehrt."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile

import lager
import protokoll

ZIEL = os.path.join(lager.ORDNER, 'fuer-claude')
MESS = os.path.join(ZIEL, 'messdaten')
GRENZE = 3e9          # Bytes fuer Messdaten insgesamt
TAKT = 600            # Sekunden zwischen zwei Durchgaengen
PROBLEM = re.compile(r'(?:fehlt bei|nicht sicher bei|fällt auf|unklar: \d+ \(\w+|Bilder für Jellyfin: \d+ \(\w+|nur Jellyfin bei \d+ \() E(\d+)')


def lesbar(pfad, ordner=False):
    """Fuer die Netzwerkfreigabe lesbar machen; der Einstellungsordner selbst bleibt fuer andere nur durchquerbar"""
    try:
        os.chmod(pfad, 0o755 if ordner else 0o644)
    except OSError:
        pass


def schreiben(name, text):
    tmp = os.path.join(ZIEL, '.' + name)
    with open(tmp, 'w', encoding='utf-8') as h:
        h.write(text)
    lesbar(tmp)
    os.replace(tmp, os.path.join(ZIEL, name))


def gesucht():
    """{(serie, staffel): (Name, Grund, Stempel)} fuer alle Staffeln, bei denen etwas nicht passt"""
    out = {}
    for r in lager.lies('''SELECT u.serie, u.staffel, u.text u, u.auffaellig, COALESCE(v.text, '') v,
                           (SELECT sname FROM folge f WHERE f.serie=u.serie LIMIT 1) s FROM ueberblick u
                           LEFT JOIN vergleich v ON v.serie=u.serie AND v.staffel=u.staffel'''):
        unklar = re.search(r'unklar: |Bilder für Jellyfin: ', r['v'])
        if r['s'] and (r['auffaellig'] == 1 or unklar):
            zeiten = lager.lies('''SELECT z.id, z.art, z.von, z.bis, z.sicher, z.urteil FROM zeit z JOIN folge f ON f.id=z.id
                                   WHERE f.serie=? AND f.staffel=? ORDER BY z.id, z.art''', r['serie'], r['staffel'])
            stempel = hashlib.sha1(json.dumps([r['u'], r['v'], [tuple(z.values()) for z in zeiten]]).encode()).hexdigest()[:12]
            out[(r['serie'], r['staffel'])] = (r['s'], r['u'] + ('\n' + r['v'] if r['v'] else ''), stempel)
    return out


def dringend(grund):
    """Reihenfolge fuer den begrenzten Platz: erst Staffeln ohne Abspann, dann mit fehlendem Abspann, dann der Rest"""
    if 'Abspann nirgends' in grund:
        return 0
    return 1 if re.search(r'Abspann \d+/\d+[^|]*fehlt bei', grund) else 2


def dateiname(name, staffel):
    return '%s-S%02d.zip' % (re.sub(r'[^A-Za-z0-9]+', '-', name).strip('-')[:40] or 'Serie', staffel)


def packen(serie, staffel, grund, pfad):
    folgen = lager.lies('SELECT * FROM folge WHERE serie=? AND staffel=? ORDER BY nr', serie, staffel)
    nr = next((int(m.group(1)) for m in PROBLEM.finditer(grund)), None)
    bsp = next((f for f in folgen if f['nr'] == nr and f['dauer']), None) or next((f for f in folgen if f['dauer']), None)
    zeiten = []
    for f in folgen:
        z = {x['art']: {k: x[k] for k in ('von', 'bis', 'sicher', 'grund', 'urteil', 'ein_von', 'ein_bis', 'wir')}
             for x in lager.lies('SELECT * FROM zeit WHERE id=?', f['id'])}
        b = lager.lies('SELECT zeiten FROM bisher WHERE id=?', f['id'])
        zeiten.append({'id': f['id'], 'nr': f['nr'], 'titel': f['titel'][:80], 'dauer': f['dauer'], 'fehler': f['fehler'],
                       'bisher': json.loads(b[0]['zeiten'] or '{}') if b else {}, 'zeiten': z})
    tmp = pfad + '.tmp'
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_STORED) as z:
        z.writestr('zeiten.json', json.dumps({'folge': bsp and bsp['nr'], 'grund': grund, 'folgen': zeiten}, ensure_ascii=False, indent=1))
        for f in folgen:
            if os.path.exists(lager.datei(f['id']) + '.npz'):
                z.write(lager.datei(f['id']) + '.npz', 'E%03d.npz' % f['nr'])
        if bsp and os.path.exists(bsp['pfad']):
            for name, ab, takt in (('anfang', 0, 4), ('schluss', max(0, bsp['dauer'] - 360), 3)):
                r = subprocess.run(['nice', '-n', '19', 'ffmpeg', '-v', 'error', '-nostdin', '-ss', '%.2f' % ab, '-t', '%d' % (takt * 120),
                                    '-i', bsp['pfad'], '-frames:v', '1', '-vf', 'fps=1/%d,scale=192:-2,tile=10x12' % takt, '-q:v', '4',
                                    '-f', 'mjpeg', 'pipe:1'], timeout=300, capture_output=True)
                if r.stdout:
                    z.writestr('%s-E%02d-ab%d-alle%ds.jpg' % (name, bsp['nr'], ab, takt), r.stdout)
    lesbar(tmp)
    os.replace(tmp, pfad)


def durchgang(version):
    os.makedirs(MESS, exist_ok=True)
    try:
        os.chmod(lager.ORDNER, os.stat(lager.ORDNER).st_mode & 0o7777 | 0o711)  # nur durchqueren, nicht auflisten
    except OSError:
        pass
    lesbar(ZIEL, True)
    lesbar(MESS, True)
    kopf = protokoll.kopf(version)
    schreiben('auffaellig.txt', '\n'.join(kopf + protokoll.auffaelliges()) + '\n')
    schreiben('vergleich.txt', '\n'.join(kopf + protokoll.vergleich()) + '\n')
    schreiben('protokoll.txt', '\n'.join(kopf + protokoll.ende(3000)) + '\n')
    urteile = lager.lies('''SELECT f.sname, f.staffel, f.nr, z.art, z.von, z.bis, z.urteil, z.grund, z.wir FROM zeit z JOIN folge f ON f.id=z.id
                            WHERE z.urteil!='' OR z.ein_von IS NOT NULL AND z.grund LIKE 'von %' ORDER BY f.sname, f.staffel, f.nr''')
    schreiben('urteile.json', json.dumps(urteile, ensure_ascii=False, indent=1))
    try:
        alt = json.load(open(os.path.join(ZIEL, 'inhalt.json'), encoding='utf-8'))
    except (OSError, ValueError):
        alt = {}
    neu, platz = {}, GRENZE
    for (serie, staffel), (name, grund, stempel) in sorted(gesucht().items(), key=lambda x: (dringend(x[1][1]), x[1][0].lower(), x[0][1])):
        datei = dateiname(name, staffel)
        pfad = os.path.join(MESS, datei)
        if alt.get(datei, {}).get('stempel') != stempel or not os.path.exists(pfad):
            if platz < 60e6:
                continue
            try:
                packen(serie, staffel, grund, pfad)
            except (OSError, subprocess.TimeoutExpired) as e:
                protokoll.schreib('Ordner für Claude: %s Staffel %d: %s' % (name, staffel, e))
                continue
        platz -= os.path.getsize(pfad)
        neu[datei] = {'serie': name, 'staffel': staffel, 'grund': grund, 'stempel': stempel,
                      'stand': alt.get(datei, {}).get('stand') if alt.get(datei, {}).get('stempel') == stempel else time.strftime('%Y-%m-%d %H:%M')}
        schreiben('inhalt.json', json.dumps(neu, ensure_ascii=False, indent=1))
    for d in os.listdir(MESS):
        if d not in neu:
            os.remove(os.path.join(MESS, d))
    schreiben('inhalt.json', json.dumps(neu, ensure_ascii=False, indent=1))
    schreiben('LIESMICH.txt', 'Dieser Ordner wird von tvkino-erkennung alle %d Minuten erneuert. Stand: %s.\n'
              'auffaellig.txt, vergleich.txt und protokoll.txt wie auf der Seite, urteile.json mit allen Urteilen und Korrekturen,\n'
              'messdaten/ mit je einer Datei pro auffälliger Staffel (Liste und Grund in inhalt.json). Keine Anmeldedaten.\n'
              % (TAKT // 60, time.strftime('%Y-%m-%d %H:%M')))


def laufen(version):
    time.sleep(60)
    while True:
        try:
            durchgang(version)
        except Exception as e:  # der Ordner darf die Erkennung nie stoeren
            protokoll.schreib('Ordner für Claude: %s: %s' % (type(e).__name__, e))
        time.sleep(TAKT)


def starten(version):
    if os.environ.get('FUER_CLAUDE', '1') != '0':
        threading.Thread(target=laufen, args=(version,), daemon=True).start()


def entfernen():
    shutil.rmtree(ZIEL, ignore_errors=True)
