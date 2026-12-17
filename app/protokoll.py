"""Protokoll zum Nachsehen, warum etwas langsam ist oder nicht klappt. Der API-Schluessel kommt hier nie hinein."""
import functools
import os
import subprocess
import threading
import time

import lager

DATEI = os.path.join(lager.ORDNER, 'protokoll.txt')
SCHLOSS = threading.Lock()


def schreib(text):
    zeile = time.strftime('%d.%m. %H:%M:%S ') + ' '.join(str(text).split()) + '\n'
    print(zeile, end='', flush=True)
    with SCHLOSS:
        try:
            if os.path.exists(DATEI) and os.path.getsize(DATEI) > 600_000:
                os.replace(DATEI, DATEI + '.alt')
            with open(DATEI, 'a') as f:
                f.write(zeile)
        except OSError:
            pass


def leeren():
    with SCHLOSS:
        for n in (DATEI, DATEI + '.alt'):
            if os.path.exists(n):
                os.remove(n)
    schreib('Protokoll geleert')


def zeile(pfad, ersatz='?'):
    try:
        with open(pfad) as f:
            return f.read().strip()
    except OSError:
        return ersatz


def drossel():
    """Sekunden, die der Container schon vom Prozessor-Limit gebremst wurde"""
    for z in zeile('/sys/fs/cgroup/cpu.stat', '').split('\n'):
        if z.startswith('throttled_usec'):
            return int(z.split()[1]) / 1e6
    return 0


def lesetempo(pfad, menge=48 << 20):
    """MB/s beim Lesen mitten aus der Datei"""
    t, n = time.time(), 0
    with open(pfad, 'rb', buffering=0) as f:
        f.seek(max(0, os.path.getsize(pfad) // 2 - menge // 2))
        while n < menge and time.time() - t < 10:
            d = f.read(1 << 20)
            if not d:
                break
            n += len(d)
    return n / 1e6 / max(.001, time.time() - t)


@functools.lru_cache(1)
def ffmpeg():
    try:
        return subprocess.run(['ffmpeg', '-version'], capture_output=True, timeout=10).stdout.decode().split('\n')[0][:60]
    except (OSError, subprocess.TimeoutExpired):
        return 'ffmpeg fehlt'


def kopf(version):
    modell = next((z.split(':', 1)[1].strip() for z in zeile('/proc/cpuinfo', '').split('\n') if z.startswith('model name')), '?')
    limit = zeile('/sys/fs/cgroup/cpu.max', '').split()
    try:
        kerne = '%.1f' % (int(limit[0]) / int(limit[1]))
    except (IndexError, ValueError):
        kerne = 'kein Limit'
    speicher = next((z.split()[1] for z in zeile('/proc/meminfo', '').split('\n') if z.startswith('MemAvailable')), '0')
    return ['Version %s | %s | %s Threads, erlaubt: %s | Last %s | frei %.1f GB RAM | %s' % (
                version, modell, os.cpu_count(), kerne, zeile('/proc/loadavg')[:14], int(speicher) / 1e6, ffmpeg()),
            'Einstellungen: ' + ', '.join('%s=%s' % (k, lager.wert(k, '0')) for k in ('sofort', 'nachts', 'ab', 'bisuhr', 'durch', 'pause')), urteile()]


def urteile():
    r = lager.lies("SELECT art, sicher, CASE WHEN grund='von dir eingegeben' THEN 'berichtigt' WHEN grund='von Jellyfin übernommen' THEN 'von Jellyfin' ELSE urteil END u, COUNT(*) n FROM zeit GROUP BY 1, 2, 3")
    return 'Bilanz: ' + (', '.join('%s %s %s: %d' % (z['art'], z['sicher'], z['u'] or 'ohne Urteil', z['n']) for z in r) or 'noch nichts')


def auffaelliges():
    """Alle verglichenen Staffeln in je einer Zeile, nur die mit Luecken oder Ausreissern"""
    alle = lager.lies('SELECT COUNT(*) n, COALESCE(SUM(auffaellig=1), 0) a, COALESCE(SUM(auffaellig=2), 0) i FROM ueberblick')[0]
    fehler = lager.lies("SELECT sname, staffel, nr, fehler FROM folge WHERE fehler!='' ORDER BY sname, staffel, nr LIMIT 60")
    r = lager.lies("""SELECT (SELECT sname FROM folge f WHERE f.serie=u.serie LIMIT 1) s, staffel, text FROM ueberblick u WHERE auffaellig=1
                      ORDER BY s COLLATE NOCASE, staffel LIMIT 400""")
    ohne = {}
    for x in lager.lies("""SELECT (SELECT sname FROM folge f WHERE f.serie=u.serie LIMIT 1) s, staffel FROM ueberblick u WHERE auffaellig=2
                           ORDER BY s COLLATE NOCASE, staffel"""):
        ohne.setdefault(x['s'] or '?', []).append(str(x['staffel']))
    return ['%d Staffeln verglichen, %d davon auffällig, %d sonst in Ordnung, aber ohne Intro' % (alle['n'], alle['a'], alle['i'])] + [
        'Ohne Intro: ' + '; '.join('%s (Staffel %s)' % (s, ', '.join(n)) for s, n in ohne.items())] * bool(ohne) + [
        '%s, Staffel %d: %s' % (x['s'], x['staffel'], x['text']) for x in r if x['s']] + [
        'FEHLER %s S%02dE%02d: %s' % (x['sname'], x['staffel'], x['nr'], x['fehler']) for x in fehler]


def vergleich():
    """Je Staffel eine Zeile, wo Jellyfin und die eigene Erkennung auseinanderliegen"""
    r = lager.lies("""SELECT (SELECT sname FROM folge f WHERE f.serie=v.serie LIMIT 1) s, staffel, text, anders FROM vergleich v
                      ORDER BY s COLLATE NOCASE, staffel""")
    r = [x for x in r if x['s']]
    anders = [x for x in r if x['anders']]
    return ['Vergleich mit Jellyfin: %d Staffeln verglichen, %d davon mit Unterschieden' % (len(r), len(anders))] + [
        '%s, Staffel %d: %s' % (x['s'], x['staffel'], x['text']) for x in anders[:600]]


def ende(zeilen=500):
    return (zeile(DATEI + '.alt', '') + '\n' + zeile(DATEI, '')).strip().split('\n')[-zeilen:]
