"""Messen einer Folge (Bild und Ton) und Suchen nach Rueckblick, Intro und Abspann im Vergleich der Staffel."""
import json
import multiprocessing
import os
import re
import subprocess
import threading
from concurrent.futures import ProcessPoolExecutor

import numpy as np

REGELN = 31                 # hochzaehlen, wenn sich die Auswertung aendert: dann wird alles neu verglichen
FPS = 2
KERNE = int(os.environ.get('KERNE', max(1, (os.cpu_count() or 2) - 2)))
ENDE = 600                 # so viele Sekunden am Schluss werden fuer den Abspann genau angesehen
ITEM = 1365 / 11025        # Abstand zweier Werte im Ton-Abdruck in Sekunden
POP = np.array([bin(i).count('1') for i in range(65536)], dtype=np.uint8)
SICHER, MITTEL, UNSICHER = 'sicher', 'mittel', 'unsicher'
WACKLIG = 'wacklig'        # wird eingetragen, steht aber zum freiwilligen Nachsehen auf der Seite
laufend = {}               # ziel -> {'pid', 'datei', 'dauer', 'pausiert'} der gerade laufenden Messungen


def anteile():
    """Wie weit jede laufende Messung ist (0 bis 1)"""
    out = []
    for x in list(laufend.values()):
        try:
            out.append(min(1, os.path.getsize(x['datei']) / 336 / FPS / x['dauer']))
        except (OSError, ZeroDivisionError):
            out.append(0)
    return out


def signal_an_alle(welches):
    for x in list(laufend.values()):
        try:
            os.kill(x['pid'], welches)
        except ProcessLookupError:
            pass



class Abbruch(Exception):
    pass


def probe(pfad):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration:chapter=start_time:stream=codec_type,codec_name,width,height,pix_fmt,avg_frame_rate',
                          '-show_chapters', '-of', 'json', pfad], capture_output=True, timeout=120).stdout
    d = json.loads(out or b'{}')
    return (float(d.get('format', {}).get('duration') or 0), [float(c['start_time']) for c in d.get('chapters', [])],
            any(s.get('codec_type') == 'audio' for s in d.get('streams', [])),
            next((s for s in d.get('streams', []) if s.get('codec_type') == 'video'), {}))


def messen(pfad, ziel, stopp=None):
    """Eine Folge einmal ganz durchlesen. Ergebnis: kleine Bilder, Werte vom Schluss, Ton-Abdruck, Kapitel."""
    dauer, kapitel, ton, video = probe(pfad)
    if dauer < 240:
        raise ValueError('Datei zu kurz oder nicht lesbar')
    ab = np.ceil(max(0, dauer - ENDE) * FPS) / FPS
    klein, fp = ziel + '.klein', ziel + '.fp'
    cmd = ['nice', '-n', '15', 'ffmpeg', '-v', 'error', '-nostdin', '-y',
           '-skip_frame', 'noref',  # Bilder, auf die kein anderes aufbaut, auslassen: halbe Rechenzeit
           '-i', pfad, '-filter_complex',
           '[0:v:0]fps=%d,split[a][b];[a]scale=24:14:flags=area,format=gray[x];'
           '[b]trim=start=%.2f,setpts=PTS-STARTPTS,scale=256:144:flags=area,format=rgb24[y]' % (FPS, ab),
           '-map', '[x]', '-fps_mode', 'passthrough', '-f', 'rawvideo', klein, '-map', '[y]', '-fps_mode', 'passthrough', '-f', 'rawvideo', 'pipe:1']
    if ton:
        cmd += ['-map', '0:a:0', '-ac', '2', '-f', 'chromaprint', '-fp_format', 'raw', fp]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    info = laufend[ziel] = {'pid': p.pid, 'datei': klein, 'dauer': dauer, 'pausiert': 0, 'cpu': 0, 'video': '%s %sx%s %s %s B/s' % tuple(
        video.get(k, '?') for k in ('codec_name', 'width', 'height', 'pix_fmt', 'avg_frame_rate'))}
    fehler = []
    leser = threading.Thread(target=lambda: fehler.append(p.stderr.read()), daemon=True)
    leser.start()
    werte, gross = [], 256 * 144 * 3
    try:
        while True:
            roh = p.stdout.read(gross)
            if len(roh) < gross:
                break
            f = np.frombuffer(roh, np.uint8).reshape(144, 256, 3)
            hoch, tief = f.max(2), f.min(2)
            werte.append(((hoch < 12).mean(), (hoch > 120).mean(), (hoch - tief)[7:].mean()))
        _, status, verbrauch = os.wait4(p.pid, 0)
        code = p.returncode = os.waitstatus_to_exitcode(status)
        laufend.pop(ziel, None)
        info['cpu'] = verbrauch.ru_utime + verbrauch.ru_stime
        leser.join(5)
        if stopp and stopp():
            raise Abbruch()
        gelesen = os.path.getsize(klein) / 336 / FPS if os.path.exists(klein) else 0
        if not werte and gelesen:
            raise ValueError('Datei unvollständig: Video endet schon bei %d:%02d von %d:%02d' % (*divmod(int(gelesen), 60), *divmod(int(dauer), 60)))
        if code or not os.path.exists(klein):
            raise ValueError('ffmpeg: ' + (fehler[0].decode('utf-8', 'replace').strip()[-200:] if fehler else str(code)))
        bilder = np.fromfile(klein, np.uint8)
        bilder = bilder[:len(bilder) // 336 * 336].reshape(-1, 14, 24)
        abdruck = np.fromfile(fp, '<u4') if ton and os.path.exists(fp) else np.zeros(0, 'u4')
        np.savez_compressed(ziel + '.tmp.npz', bilder=bilder, werte=np.array(werte, np.float32).reshape(-1, 3),
                            ab=ab, dauer=dauer, kapitel=np.array(kapitel), ton=abdruck)
        os.replace(ziel + '.tmp.npz', ziel + '.npz')
        return info
    finally:
        laufend.pop(ziel, None)
        if p.poll() is None:
            p.kill()
            p.wait()
        for name in (klein, fp, ziel + '.tmp.npz'):
            if os.path.exists(name):
                os.remove(name)


def laden(ziel):
    with np.load(ziel + '.npz') as d:
        m = {k: (float(d[k]) if k in ('ab', 'dauer') else d[k]) for k in d.files}
    # Manche Datei gibt mehr an, als wirklich drin ist. Gerechnet wird bis zum letzten Bild.
    m['angabe'] = m['dauer']
    if len(m['bilder']) / FPS < m['dauer'] - 5:
        m['dauer'] = len(m['bilder']) / FPS
    return m


# ---------------------------------------------------------------- Abspann
def laeufe(c, luecke):
    """Zusammenhaengende Strecken, kurze Luecken werden ueberbrueckt: [(von, bis)]"""
    idx = np.where(c)[0]
    if not len(idx):
        return []
    teile = np.split(idx, np.where(np.diff(idx) > luecke)[0] + 1)
    return [(int(t[0]), int(t[-1]) + 1) for t in teile]


def abspann_bild(m):
    """Helle Schrift auf schwarzem Grund. (Beginn, Ende) oder None"""
    if not len(m['werte']):
        return None
    dunkel, hell, bunt = m['werte'].T
    c = (dunkel > .80) & (bunt < 4) & (hell < .2)
    def strecken(schrift):
        out = []
        for von, bis in laeufe(c, 14 * FPS):
            anfang = von
            while von < bis and not schrift[von:von + 3 * FPS].any():
                von += 1
            if von - anfang <= 8 * FPS and (dunkel[anfang:von] > .97).all():
                von = anfang  # der Schnitt auf Schwarz gehoert schon zum Abspann
            if bis - von >= 15 * FPS and schrift[von:bis].mean() > .5:
                out.append((m['ab'] + von / FPS, m['ab'] + bis / FPS))
        return out
    gut = strecken(c & (hell > .0008))
    if gut:
        m['strecken'] = gut
        # Kurze Schrift, dann noch Bonusmaterial, dann der lange Abspann bis zum Schluss: erst der zaehlt, sonst fiele das dazwischen weg
        a, z = gut[0], gut[-1]
        if z[0] - a[1] >= 20 and z[1] - z[0] > 1.5 * (a[1] - a[0]) and ende_von(m, z[1]) == m['dauer']:
            m['bonus'] = True
            return z
        return a
    # Bei HDR bleibt auch weisse Schrift dunkel: dann zaehlt, dass nicht alles schwarz ist, und die laengste Strecke
    gut = strecken(c & (dunkel < .995) & (dunkel > .85))
    return max(gut, key=lambda x: x[1] - x[0]) if gut else grau(m)


def grau(m):
    """Manche Dateien haben kein echtes Schwarz, sondern Dunkelgrau: Schrift auf einer ruhigen, gleichmaessig dunklen Flaeche
    am Schluss. (Beginn, Ende) oder None"""
    ab = int(round(m['ab'] * FPS))
    n = min(len(m['werte']), len(m['bilder']) - ab)
    if n < 20 * FPS:
        return None
    g = m['bilder'][ab:ab + n].reshape(n, -1).astype(np.int16)
    _, hell, bunt = m['werte'][:n].T
    grund = np.median(g, 1)
    ruhig = (np.abs(g - grund[:, None]) <= 3).mean(1) > .6
    c = ruhig & (grund >= 8) & (grund <= 45) & (hell < .2) & (bunt < 8)
    for von, bis in laeufe(c, 5 * FPS):
        teil = slice(von, bis)
        mitte = np.median(grund[teil][c[teil]])
        if bis - von >= 20 * FPS and c[teil].mean() > .85 and (np.abs(grund[teil][c[teil]] - mitte) <= 2).mean() > .9 and (
                hell[teil] > .0008).mean() > .5 and ende_von(m, m['ab'] + bis / FPS) == m['dauer']:
            m['grau'] = True
            return m['ab'] + von / FPS, m['ab'] + bis / FPS
    return None


def ende_von(m, bis):
    """Nach der Schrift kommen oft noch Logos auf Schwarz, die gehoeren dazu. Eine Szene danach nicht."""
    rest = m['werte'][int((bis - m['ab']) * FPS):, 0]
    if bis >= m['dauer'] - 20 or (bis > m['dauer'] - 45 and len(rest) and (rest > .8).mean() > .6):
        return m['dauer']
    return bis


def anderes_format(m, t):
    """Abspann ueber Bildern: direkt vor der Schrift auf Schwarz laeuft ein Stueck in anderem Bildformat (Balken), das mit
    einem schwarzen Schnitt beginnt. Rueckgabe: dessen Beginn oder None"""
    b, k = m['bilder'], int(round(t * FPS))
    if k > len(b) or k < 600:
        return None
    best = None
    for rand in (b[:, [0, 13]].reshape(len(b), -1), b[:, :, [0, 23]].reshape(len(b), -1)):
        balken = rand.max(1) < 12
        if balken[60 * FPS:max(0, k - 300 * FPS)].mean() > .3:
            continue  # die ganze Folge hat schon Balken
        i = k
        while i > 0 and k - i < 300 * FPS and balken[max(0, i - 3):i].any():
            i -= 1
        while i < k and not balken[i]:
            i += 1
        schwarz = b[i:i + 3 * FPS].reshape(-1, 336).max(1) < 12
        if k - i >= 20 * FPS and k - i < 300 * FPS and balken[i:k].mean() > .95 and schwarz.any():
            best = min(best or 1e9, i / FPS)
    return best


def vorziehen(m, t, hoechstens=12):
    """Liegt die Kapitelmarke mitten in der Schrift auf Schwarz, bis zum Beginn der Schwarzflaeche zurueckgehen"""
    if not len(m['werte']):
        return t
    dunkel, hell, bunt = m['werte'].T
    k = int(round((t - m['ab']) * FPS))
    if not 0 < k < len(dunkel):
        return t
    i = k
    while i > 0 and k - i < hoechstens * FPS and dunkel[i - 1] > .88 and bunt[i - 1] < 4 and hell[i - 1] < .1:
        i -= 1
    if k - i < 2 or k - i >= hoechstens * FPS or not (hell[i:k] > .0008).any():
        return t
    return m['ab'] + i / FPS


def kuerzen(m, b, rest):
    """Die dunkle Strecke b beginnt schon in der letzten Szene: dort anfangen, wo der Abspann in den anderen Folgen beginnt.
    Rueckgabe: neuer Beginn oder None, wenn das nicht passt"""
    schluss = b[1] if b[1] < m['dauer'] - 45 else m['dauer']  # danach kann noch etwas anderes kommen, etwa eine Vorschau
    ziel = schluss - rest
    if not b[0] + 6 < ziel:
        return None
    dunkel = m['werte'][:, 0] > .88
    k = int(round((ziel - m['ab']) * FPS))
    if k - 6 * FPS < 0 or dunkel[k + 3 * FPS:int((b[1] - m['ab']) * FPS) - 8 * FPS].mean() < .85:
        return None
    hell = np.where(~dunkel[k - 6 * FPS:k + 6 * FPS])[0]
    i = k - 6 * FPS + (int(hell[-1]) + 1 if len(hell) else 6 * FPS)
    # Eine dunkle Szene hat Farbe und helle Stellen. Steht davor schon farblose Schrift auf Schwarz, ist der Abspann in dieser
    # Folge wirklich laenger: so weit zurueckgehen, wie es so aussieht
    tafel = (m['werte'][:, 0] > .9) & (m['werte'][:, 2] < 1.5) & (m['werte'][:, 1] < .05)
    anfang, luecke = max(0, int(round((b[0] - m['ab']) * FPS))), 0
    for j in range(i - 1, anfang - 1, -1):
        luecke = 0 if tafel[j] else luecke + 1
        if luecke > 2:
            break
        if tafel[j]:
            i = j
    return m['ab'] + i / FPS


def schrift_davor(m, t, luecke=2):
    """Vor den gleichen Schlussbildern laeuft oft schon Schrift auf Schwarz (Regie, Buch, Darsteller):
    so weit zurueckgehen, wie es farblos und fast schwarz bleibt, und dort beginnen, wo es eindeutig Schrift oder Schwarz ist"""
    if not len(m['werte']):
        return t
    dunkel, hell, bunt = m['werte'].T
    schwarz = (dunkel > .99) & (hell < .0001)
    streng = (dunkel > .9) & (bunt < 1.5) & (hell < .05) | schwarz
    locker = (dunkel > .85) & (bunt < 2) & (hell < .06) | schwarz
    k = min(int(round((t - m['ab']) * FPS)), len(dunkel))
    i, g = k, 0
    for j in range(k - 1, -1, -1):
        g = 0 if locker[j] else g + 1
        if g > luecke * FPS:
            break
        if locker[j]:
            i = j
    while i < k and not streng[i]:
        i += 1
    return m['ab'] + i / FPS


def schwarz_davor(m, t, hoechstens=10):
    """Nach einer dunklen Szene wird es erst ganz schwarz, die Schrift kommt Sekunden spaeter: schon das Schwarz gehoert zum
    Abspann. Rueckgabe: Beginn der reinen Schwarzflaeche direkt vor der Schrift, sonst t unveraendert"""
    if not len(m['werte']):
        return t
    dunkel, hell, bunt = m['werte'].T
    schwarz, schrift = (dunkel > .99) & (hell < .0001), (dunkel > .88) & (bunt < 4) & (hell < .2)
    k = min(int(round((t - m['ab']) * FPS)), len(dunkel))
    while k > 0 and not schwarz[k - 1] and schrift[k - 1] and k > (t - m['ab'] - 3) * FPS:
        k -= 1  # t liegt vielleicht schon ein wenig in der Schrift
    i = k
    while i > 0 and schwarz[i - 1] and k - i <= hoechstens * FPS:
        i -= 1
    return m['ab'] + i / FPS if FPS <= k - i <= hoechstens * FPS else t


def schwarz_vor_musik(m, t, hoechstens=20):
    """Die Abspannmusik setzt oft erst nach dem Schnitt auf Schwarz ein: bis zu dessen Beginn zurueckgehen"""
    if not len(m['werte']):
        return t
    dunkel, hell, bunt = m['werte'].T
    dunkelheit = (dunkel > .95) & (bunt < 4) & (hell < .2)
    k = int(round((t - m['ab']) * FPS))
    k = next((x for x in range(min(k + 2, len(dunkel)), max(0, k - 3), -1) if dunkelheit[x - 1]), 0)
    i = k
    while i > 0 and dunkelheit[i - 1] and k - i <= hoechstens * FPS:
        i -= 1
    return m['ab'] + i / FPS if FPS <= k - i <= hoechstens * FPS else t


NAMEN = {  # so heissen Kapitel, die jemand von Hand benannt hat
    'Outro': re.compile(r'^[\W\d_]*(the\s+)?((end|ending|closing|final)\s+(credits?|titles?)|credits?)(\s+(start|roll|theme|song))?\W*$|'
                        r'^[\W\d_]*(outro|ending|abspann|ed\s*\d*|cast\s+list)\W*$', re.I),
    'Intro': re.compile(r'^[\W\d_]*(intro|introduction|vorspann|op\s*\d*|opening(\s+(credits?|titles?|theme|song|sequence))?|'
                        r'(main\s+)?title\s+(sequence|theme|song)|main\s+titles?)\W*$', re.I),
    'Recap': re.compile(r'^[\W\d_]*(recap|previously(\s+on\b.*)?|r(ü|ue)ckblick|was\s+bisher\s+geschah.*)\W*$', re.I)}


def kapitelnamen(pfad):
    """[(Beginn, Ende, Name)] der benannten Kapitel"""
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_chapters', '-of', 'json', pfad], capture_output=True, timeout=60).stdout
    return [(float(c['start_time']), float(c['end_time']), c['tags']['title'].strip()) for c in json.loads(out or b'{}').get('chapters', [])
            if (c.get('tags') or {}).get('title')]


def benannt(ms, art, fertig):
    """Was Kapitelnamen verraten, mit den eigenen Funden (fertig) abgeglichen"""
    kap = []
    for m in ms:
        treffer = [(v, b) for v, b, n in m.get('namen', []) if NAMEN[art].match(n) and not (art == 'Outro' and n.lower().startswith('opening'))]
        if art == 'Outro':
            treffer = [(v, m['dauer'] if b > m['dauer'] - 5 else b) for v, b in treffer if v > m['dauer'] / 2 and 8 < m['dauer'] - v < ENDE]
        else:
            treffer = [x for x in treffer if 8 <= x[1] - x[0] <= (170 if art == 'Intro' else 300) and x[0] < m['dauer'] * .5 and (art == 'Intro' or x[0] < 5)]
        kap.append(treffer[-1 if art == 'Outro' else 0] if treffer else None)
    out = []
    for m, f, k in zip(ms, fertig, kap):
        if not k:
            out.append(f)
            continue
        von, bis = k
        if art == 'Outro':
            von = schwarz_davor(m, vorziehen(m, von))
            # eigene sichere Zeit bleibt, ausser der Abspann beginnt laut Kapitel schon frueher, etwa ueber Bildern
            if f and f[2] == SICHER and not 3 < f[0] - von < 150:
                out.append(f)
            else:
                out.append((von, bis, SICHER, 'Kapitel heißt so'))
            continue
        if f and f[2] == SICHER:
            out.append(f)
            continue
        oft = sum(1 for x in kap if x and abs((x[1] - x[0]) - (bis - von)) <= (5 if art == 'Intro' else 60)) >= 3
        einig = f and abs(f[0] - von) <= 5 and abs(f[1] - bis) <= 5
        out.append((von, bis, SICHER if oft or einig or art == 'Recap' else MITTEL, 'Kapitel heißt so'))
    return out


def gleiche_schlussbilder(ms, luecke=4):
    """Je Folge die laengste Strecke am Schluss, deren Bilder auch am Schluss von mindestens zwei anderen Folgen vorkommen:
    (Beginn, Ende) in Sekunden oder None"""
    teile = []
    for m in ms:
        n = min(ENDE * FPS, len(m['bilder']))
        b = m['bilder'][len(m['bilder']) - n:]
        v = b[:, 2:12].reshape(n, -1).astype(np.float32)
        gut = v.std(1) > 4
        v -= v.mean(1, keepdims=True)
        teile.append((v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-6), gut, len(m['bilder']) - n))
    out = []
    for i, (v, gut, ab) in enumerate(teile):
        treffer = np.zeros(len(v), int)
        for j, (w, h, _) in enumerate(teile):
            if j != i and h.any():
                treffer += ((v @ w[h].T).max(1) > .95) & gut
        best = None
        for von, bis in laeufe(treffer >= 2, luecke * FPS):
            if not best or bis - von > best[1] - best[0]:
                best = (von, bis)
        out.append(((ab + best[0]) / FPS, (ab + best[1]) / FPS) if best and best[1] - best[0] >= 10 * FPS else None)
    return out


def kleines_bild(ms):
    """Abspann neben verkleinertem Bild (z. B. Shameless): oben links laeuft die Szene klein weiter, rechts daneben ist
    alles schwarz, darunter steht die Schrift. Je Folge die laengste solche Strecke kurz vor dem Ende: (Beginn, Ende) oder None"""
    out = []
    for m in ms:
        n = min(ENDE * FPS, len(m['bilder']))
        ab = len(m['bilder']) - n
        b = m['bilder'][ab:].astype(np.int16)
        best = None
        for rand, bild in ((slice(17, 24), slice(0, 16)), (slice(0, 7), slice(8, 24))):
            r = b[:, :10, rand]
            c = (r.mean((1, 2)) < 8) & (r.max((1, 2)) < 70) & (b[:, :10, bild].reshape(n, -1).std(1) > 15)
            for von, bis in laeufe(c, 3 * FPS):
                t = ((ab + von) / FPS, (ab + bis) / FPS)
                if t[1] - t[0] >= 20 and t[1] >= m['dauer'] - 90 and (not best or t[1] - t[0] > best[1] - best[0]):
                    best = t
        out.append(best)
    return out


def karten_davor(m, t, hoechstens=45, luecke=15):
    """Vor dem verkleinerten Bild kommen oft schon einzelne Schrifttafeln zwischen den letzten Szenen: zur ersten zurueck"""
    if not len(m['werte']):
        return t
    dunkel, hell, bunt = m['werte'].T
    tafel = (dunkel > .9) & (bunt < 1.5) & (hell < .05) & (hell > .0008)
    k = min(int(round((t - m['ab']) * FPS)), len(dunkel))
    i, j = k, k - 1
    while j >= 0 and k - j <= hoechstens * FPS and i - j <= luecke * FPS:
        if tafel[j]:
            i = j
        j -= 1
    return m['ab'] + i / FPS


def kurze_tafeln(ms):
    """Manche Serie (z. B. aeltere Staffeln von Mayday) zeigt nur gut 10 Sekunden Schrift auf Schwarz, danach helle Logos. Je Folge
    der Beginn einer solchen Strecke ganz am Schluss, aber nur, wenn er in mindestens drei Folgen gleich weit vor dem Ende liegt"""
    beginn = []
    for m in ms:
        fund = None
        if len(m['werte']):
            dunkel, hell, bunt = m['werte'].T
            c = (dunkel > .80) & (bunt < 4) & (hell < .2)
            for von, bis in laeufe(c, 2 * FPS):
                t = m['ab'] + von / FPS
                if bis - von >= 8 * FPS and m['dauer'] - t <= 45 and m['ab'] + bis / FPS >= m['dauer'] - 25 and (
                        hell[von:bis] > .0008).mean() > .5:
                    fund = t
                    break
        beginn.append(fund)
    rest, n = haeufung([m['dauer'] - t for m, t in zip(ms, beginn) if t is not None], 4)
    if n < 3 or n < .3 * len(ms):
        return [None] * len(ms)
    return [t if t is not None and abs(m['dauer'] - t - rest) <= 4 else None for m, t in zip(ms, beginn)]


def schnitt_davor(ms, out, weit=60):
    """Abspann, der mit einem schwarzen Schnitt und Namen ueber Bildern beginnt (z. B. Dexter: New Blood): die Schrift auf Schwarz
    kommt erst spaeter. Liegt ein kurzes Schwarz vor dem Fund in der Staffel immer gleich weit vor dem Ende, beginnt dort der
    Abspann. Je Folge der neue Beginn oder None"""
    kandidaten = []
    for m, a in zip(ms, out):
        k = []
        if a and len(m['werte']):
            dunkel, hell, _ = m['werte'].T
            schwarz = (dunkel > .97) & (hell < .0005)
            for von, bis in laeufe(schwarz, 1):
                t = m['ab'] + von / FPS
                if bis - von >= FPS and a[0] - weit <= t <= a[0] - 5 and m['ab'] + bis / FPS < a[0] - 3:
                    k.append((t, m['ab'] + bis / FPS))
        kandidaten.append(k)
    rest, n = haeufung([m['dauer'] - t for m, k in zip(ms, kandidaten) for t, _ in k], 4)
    def passt(m, t, z):  # die Schwarzstrecke reicht bis an die uebliche Stelle heran
        return m['dauer'] - z - 4 <= rest <= m['dauer'] - t + 4
    folgen = sum(any(passt(m, t, z) for t, z in k) for m, k in zip(ms, kandidaten))
    if folgen < 4 or folgen < .6 * len(ms):
        return [None] * len(ms)
    return [min((t for t, z in k if passt(m, t, z)), default=None) for m, k in zip(ms, kandidaten)]


def ruhige_strecke(m):
    """Abspann aus matter Schrift auf dunkelgrauem Grund (z. B. Into the Night): kaum Bewegung, keine Farbe, dunkel, bis zum
    Schluss, hoechstens von ein paar Logos unterbrochen. [(Beginn, Ende)] solcher Strecken in den letzten Minuten"""
    ab = int(round(m['ab'] * FPS))
    n = min(len(m['werte']), len(m['bilder']) - ab)
    if n < 60 * FPS:
        return []
    g = m['bilder'][ab:ab + n].reshape(n, -1).astype(np.int16)
    _, hell, bunt = m['werte'][:n].T
    ruhe = np.r_[0, np.abs(np.diff(g, axis=0)).mean(1)] < 5
    c = ruhe & (bunt < 8) & (np.median(g, 1) <= 20) & (hell < .02)
    return [(m['ab'] + von / FPS, m['ab'] + bis / FPS) for von, bis in laeufe(c, 6 * FPS) if bis - von >= 40 * FPS and c[von:bis].mean() > .8]


def haeufung(werte, breite):
    """Mitte der groessten Gruppe aehnlicher Werte und ihre Groesse"""
    if not werte:
        return None, 0
    w = np.array(werte)
    n = [(np.abs(w - x) <= breite).sum() for x in w]
    best = int(np.argmax(n))
    return float(np.median(w[np.abs(w - w[best]) <= breite])), int(n[best])


def kapitel_automatisch(kapitel):
    """Alle fuenf oder zehn Minuten eine Marke: die hat ein Programm gesetzt, sie sagt nichts ueber den Abspann (Mayday Staffel 1)"""
    d = np.diff(np.asarray(kapitel, float))
    return bool(len(d) >= 4 and np.median(d) >= 60 and np.median(np.abs(d - np.median(d))) < 1.5)


def abspann(ms):
    """Je Folge (Beginn, Ende, Sicherheit, Begruendung) oder None"""
    ms = [dict(m, kapitel=m['kapitel'][:0]) if kapitel_automatisch(m['kapitel']) else m for m in ms]
    bild = [abspann_bild(m) for m in ms]
    rest, n = haeufung([m['dauer'] - b[0] for m, b in zip(ms, bild) if b], 6)
    stark = n >= 3 and n >= .5 * sum(1 for b in bild if b)
    if stark:  # eine dunkle Szene kurz vorher kann auch wie Schrift auf Schwarz aussehen: die Strecke nehmen, die zur Staffel passt
        bild = [next((s for s in m.get('strecken', []) if abs(m['dauer'] - s[0] - rest) <= 6), b)
                if b and m['dauer'] - b[0] - rest > 12 else b for m, b in zip(ms, bild)]
    # letzte Kapitelmarke, wenn sie in mehreren Folgen gleich weit vor dem Ende liegt
    letzte = [m['dauer'] - m['kapitel'][-1] if len(m['kapitel']) > 1 and 15 < m['dauer'] - m['kapitel'][-1] < ENDE else None for m in ms]
    krest, kn = haeufung([x for x in letzte if x], 5)
    ton = None
    out = []
    reste = [m['dauer'] - b[0] for m, b in zip(ms, bild) if b]
    for i, (m, b) in enumerate(zip(ms, bild)):
        davor = anderes_format(m, b[0]) if b else None
        if davor is not None:
            out.append((davor, m['dauer'], SICHER, 'schwarzer Schnitt, dann anderes Bildformat bis zum Schluss'))
            continue
        nah = [k for k in m['kapitel'] if b and abs(k - b[0]) <= 3]
        ende = ende_von(m, b[1]) if b else m['dauer']
        if nah:
            out.append((vorziehen(m, float(nah[0])), ende, SICHER, 'Schrift auf Schwarz, Kapitelmarke passt'))
            continue
        r = m['dauer'] - b[0] if b else 0
        if stark and (not b or abs(r - rest) > 6):
            passend = [k for k in m['kapitel'] if abs(m['dauer'] - k - rest) <= 4]
            if passend:
                out.append((vorziehen(m, float(passend[0])), m['dauer'], SICHER, 'Kapitelmarke, wie in der Staffel'))
                continue
        if kn >= 3 and letzte[i] and abs(letzte[i] - krest) <= 5 and (not b or abs(r - letzte[i]) > 3):
            t = vorziehen(m, float(m['kapitel'][-1]))
            schwarz = t < m['kapitel'][-1]
            out.append((t, m['dauer'], SICHER if schwarz else MITTEL,
                        'Schrift auf Schwarz schon vor der Kapitelmarke' if schwarz else 'Kapitelmarke, in der Staffel gleich'))
            continue
        if b:
            kurz = kuerzen(m, b, rest) if stark and n >= 4 and not m.get('bonus') and not m.get('grau') else None
            # eine Staffel kann auch zwei Arten von Abspann haben
            if kurz is not None and 6 < r - rest <= 25 and sum(abs(r - x) <= 5 for x in reste) < 4:
                out.append((schwarz_davor(m, kurz), ende, SICHER, 'Schrift auf Schwarz, Beginn wie in der Staffel'))
            elif stark and abs(r - rest) <= 6 or sum(abs(r - x) <= 10 for x in reste) >= 4:
                out.append((schwarz_davor(m, b[0]), ende, SICHER, 'Schrift auf Schwarz, in der Staffel gleich'))
            elif m.get('bonus'):
                out.append((schwarz_davor(m, b[0]), ende, MITTEL, 'langer Abspann am Schluss, davor noch Bonusmaterial'))
            elif kurz is not None:
                out.append((schwarz_davor(m, kurz), ende, SICHER, 'Schrift auf Schwarz, Beginn wie in der Staffel'))
            elif stark and abs(r - rest) > 25:
                out.append((schwarz_davor(m, b[0]), ende, UNSICHER, 'weicht stark von den anderen Folgen ab'))
            else:
                out.append((schwarz_davor(m, b[0]), ende, MITTEL, 'Schrift auf Schwarz'))
            continue
        if ton is None:
            ton = gleicher_ton(ms, lambda x: (max(0, x['dauer'] - ENDE), x['dauer']), 20)
        t = ton[i]
        if t and t[1] > m['dauer'] - 60:
            t = (schwarz_vor_musik(m, t[0]),) + tuple(t[1:])
            passt = stark and t[2] >= 2 and abs(m['dauer'] - t[0] - rest) <= 8
            out.append((t[0], m['dauer'], SICHER if passt else MITTEL if t[2] >= 2 else UNSICHER, 'gleiche Musik am Schluss'))
        else:
            out.append(None)
    # Abspann auf einem festen Hintergrund (z. B. Banshee: Schrift auf einer Holzwand): in der Staffel immer dieselben Bilder
    if any(a is None or a[2] != SICHER for a in out):
        wand = gleiche_schlussbilder(ms)
        if sum(1 for w in wand if w and w[1] - w[0] >= 30) >= 3:
            for i, (m, a, w) in enumerate(zip(ms, out, wand)):
                if w and w[1] - w[0] >= 20 and (a is None or a[2] != SICHER):
                    schluss = ende_von(m, w[1]) if w[1] > m['dauer'] - 3 else w[1]
                    if a and a[0] < w[1] < a[1]:
                        schluss = a[1]  # die eigene Erkennung sieht den Abspann noch weiterlaufen
                    out[i] = (schwarz_davor(m, schrift_davor(m, w[0])), schluss,
                              SICHER if w[1] - w[0] >= 30 else MITTEL, 'gleiche Bilder am Schluss wie in der Staffel')
    # Abspann neben verkleinertem Bild: in der Staffel immer gleich, also sicher
    if any(a is None or a[2] != SICHER for a in out):
        klein = kleines_bild(ms)
        if sum(1 for k in klein if k) >= max(3, .5 * len(ms)):
            for i, (m, a, k) in enumerate(zip(ms, out, klein)):
                if not k:
                    continue
                schluss = m['dauer'] if m['dauer'] - k[1] <= 90 else k[1]
                if a is None or a[2] != SICHER:
                    out[i] = (schwarz_davor(m, karten_davor(m, k[0])), schluss, SICHER, 'Abspann neben verkleinertem Bild, wie in der Staffel')
                elif a[1] < schluss and k[0] - a[1] <= 20 and a[0] < k[0]:
                    out[i] = (a[0], schluss) + tuple(a[2:])  # danach laeuft er neben dem verkleinerten Bild weiter
    if any(a is None or a[2] == UNSICHER for a in out):
        kurz = kurze_tafeln(ms)
        # Ist der Abspann in der Staffel sonst laenger, waere die kurze Strecke nur sein letztes Stueck
        lang = haeufung([m['dauer'] - a[0] for m, a in zip(ms, out) if a and a[2] == SICHER], 6)
        if lang[1] >= 3 and any(t is not None and lang[0] - (m['dauer'] - t) > 6 for m, t in zip(ms, kurz)):
            kurz = [None] * len(ms)
        out = [(schwarz_davor(m, t), m['dauer'], SICHER, 'kurze Schrift auf Schwarz, in der Staffel gleich') if t is not None and (a is None or a[2] == UNSICHER) else a
               for m, a, t in zip(ms, out, kurz)]
    out = [(t, a[1], SICHER, a[3] + ', davor schwarzer Schnitt wie in der Staffel') if t is not None else a
           for a, t in zip(out, schnitt_davor(ms, out))]
    # Der Fund ist nur das letzte Stueck einer langen ruhigen, dunklen Strecke: der Abspann beginnt schon an deren Anfang
    # (in der Staffel mehrfach gleich weit vor dem Ende, sonst ist es eher eine ruhige dunkle Schlussszene)
    lang = []
    for m, a in zip(ms, out):
        r = [r for r in (ruhige_strecke(m) if a else []) if r[0] < a[0] - 15 and a[0] - 25 <= r[1] and r[0] - 5 <= a[0]
             and r[1] >= m['dauer'] - 90]
        lang.append(min(r) if r else None)
    rest, n = haeufung([m['dauer'] - r[0] for m, r in zip(ms, lang) if r], 15)
    if n >= 3 and n >= .5 * len(ms):
        out = [(schwarz_davor(m, r[0]), a[1], a[2], a[3] + ', davor schon ruhige dunkle Schrifttafeln wie in der Staffel')
               if r and abs(m['dauer'] - r[0] - rest) <= 15 else a for m, a, r in zip(ms, out, lang)]
    # Ohne Schrift auf Schwarz (z. B. Zeichentrick): liegt der Beginn in der Staffel immer gleich weit vor dem Ende, passt er
    halb = [m['dauer'] - a[0] for m, a in zip(ms, out) if a and a[2] == MITTEL]
    mitte, n = haeufung(halb, 5)
    if n >= 4 and n >= .6 * len(ms):
        out = [(a[0], a[1], SICHER, a[3] + ', immer %.0f s vor dem Ende' % mitte) if a and a[2] == MITTEL and
               abs(m['dauer'] - a[0] - mitte) <= 5 else a for m, a in zip(ms, out)]
    return out


# ---------------------------------------------------------------- Intro
def gemeinsam(a, b, kurz, grenze=8.0):
    """Laengste gleiche Tonstrecke zweier Abdruecke: (Beginn in a, Laenge) in Sekunden"""
    breit, mind = int(3 / ITEM), int(kurz / ITEM)
    best = (0.0, 0.0)
    for off in range(-len(b) + mind, len(a) - mind):
        i0 = max(0, off)
        j0 = i0 - off
        n = min(len(a) - i0, len(b) - j0)
        if n < mind:
            continue
        x = a[i0:i0 + n] ^ b[j0:j0 + n]
        s = np.cumsum(np.r_[0, (POP[x & 65535] + POP[x >> 16]).astype(np.int32)])
        gut = (s[breit:] - s[:-breit]) < grenze * breit
        if gut.sum() < mind - breit:
            continue
        d = np.diff(np.r_[0, gut.astype(np.int8), 0])
        von, bis = np.where(d == 1)[0], np.where(d == -1)[0]
        k = int((bis - von).argmax())
        laenge = (bis[k] - von[k] + breit - 1) * ITEM
        if laenge > best[1] and laenge >= kurz:
            best = ((i0 + von[k]) * ITEM, laenge)
    return best


def _einer(a):
    return gemeinsam(*a)


def vergleiche(liste):
    """Viele Tonvergleiche auf alle Kerne verteilen"""
    if KERNE < 2 or len(liste) < 8:
        return [gemeinsam(*a) for a in liste]
    with ProcessPoolExecutor(KERNE, multiprocessing.get_context('spawn'), initializer=os.nice, initargs=(15,)) as p:
        return list(p.map(_einer, liste, chunksize=2))


def gleicher_ton(ms, bereich, kurz, nachbarn=4):
    """Je Folge (Beginn, Ende, Zahl der uebereinstimmenden Folgen) oder None"""
    stuecke = []
    for m in ms:
        von, bis = bereich(m)
        stuecke.append((von, m['ton'][int(von / ITEM):int(bis / ITEM)].astype(np.uint32)))
    paare = [(i, j) for i in range(len(ms)) for j in sorted((j for j in range(len(ms)) if j != i), key=lambda j: (abs(j - i), j))[:nachbarn]
             if len(stuecke[i][1]) >= 50 and len(stuecke[j][1]) >= 50]
    merk, out = dict(zip(paare, vergleiche([(stuecke[i][1], stuecke[j][1], kurz) for i, j in paare]))), []
    for i in range(len(ms)):
        treffer = []
        for j in (j for k, j in paare if k == i):
            t, l = merk[i, j]
            if l:
                treffer.append((stuecke[i][0] + t, stuecke[i][0] + t + l))
        mitte, n = haeufung([t[0] for t in treffer], 4)
        if not n:
            out.append(None)
            continue
        nah = [t for t in treffer if abs(t[0] - mitte) <= 4]
        out.append((float(np.median([t[0] for t in nah])), float(np.median([t[1] for t in nah])), n))
    return out


def intro(ms):
    out = []
    for t in gleicher_ton(ms, lambda m: (0, min(900, m['dauer'] * .4)), 12):
        if not t or t[1] - t[0] > 170 or (t[0] < 3 and t[1] < 18):  # letzteres ist nur ein Senderlogo
            out.append(None)
            continue
        von, bis, n = t
        if n >= 2:
            out.append((von, bis, SICHER, 'gleiche Musik in %d anderen Folgen' % n))
        elif len(ms) == 2:
            out.append((von, bis, MITTEL, 'gleiche Musik in der anderen Folge'))
        else:
            out.append((von, bis, UNSICHER, 'nur in einer anderen Folge gefunden'))
    return out


def intro_nachsuchen(ms, funde, davor=()):
    """Folgen ohne Fund: das Intro der anderen auch weiter hinten suchen, manche Folge hat einen langen Vorlauf.
    Fehlen in der Staffel sichere Vorlagen, helfen die letzten Folgen der vorigen Staffel (davor)."""
    vorlagen = [(m, f) for m, f in zip(ms, funde) if f and f[2] == SICHER]
    fremd = 0
    if len(vorlagen) < 3:
        dazu = [(m, z['Intro']) for m, z in davor if 'Intro' in z][-4:]
        fremd, vorlagen = len(dazu), vorlagen + dazu
    if len(vorlagen) < 2:
        return funde
    out = []
    for m, f in zip(ms, funde):
        treffer = []
        if not f or f[2] != SICHER:
            ganz = m['ton'][:int(min(2400, m['dauer'] * .7) / ITEM)].astype(np.uint32)
            for x, g in vorlagen[:5]:
                stueck = x['ton'][int(g[0] / ITEM):int(g[1] / ITEM)].astype(np.uint32)
                a, l = gemeinsam(ganz, stueck, max(8, .6 * (g[1] - g[0])))
                if l:
                    treffer.append((a, a + l))
        mitte, n = haeufung([t[0] for t in treffer], 4)
        if n >= 2:
            nah = [t for t in treffer if abs(t[0] - mitte) <= 4]
            f = (float(np.median([t[0] for t in nah])), float(np.median([t[1] for t in nah])), SICHER, 'gleiche Musik wie das Intro in %d anderen Folgen%s' % (n, ' (vorige Staffel)' if fremd else ''))
        out.append(f)
    return out


def intro_genau(ms, funde):
    """Die Musik findet das Intro, die Bilder seine genauen Grenzen: gleiche Bilder in anderen Folgen, sonst der Schnitt auf Schwarz"""
    werte = [merkmale(m['bilder']) if f else None for m, f in zip(ms, funde)]
    laengen = [f[1] - f[0] for f in funde if f and f[2] == SICHER]
    ueblich = float(np.median(laengen)) if len(laengen) >= 3 else 1e9
    out = []
    for i, f in enumerate(funde):
        if not f:
            out.append(None)
            continue
        von, bis = f[0], f[1]
        ab, n = max(0, int(von * FPS) - 40 * FPS), int((bis - von + 65) * FPS)
        v, gut = (x[ab:ab + n] for x in werte[i])
        best, paare = np.zeros(len(v)), set()
        for j in sorted((j for j in range(len(ms)) if j != i and funde[j]), key=lambda j: abs(j - i))[:6]:
            for d in range(-5 * FPS, 5 * FPS + 1):
                b = ab + int(round((funde[j][0] - von) * FPS)) + d
                a = max(0, -b)
                w, gw = (x[b + a:b + len(v)] for x in werte[j])
                x = np.where(gut[a:a + len(w)] & gw, (v[a:a + len(w)] * w).sum(1), 0)
                if (x > .93).sum() > 5 * FPS:
                    paare.add(j)
                    best[a:a + len(w)] = np.maximum(best[a:a + len(w)], x)
        schwarz = ms[i]['bilder'][ab:ab + n].reshape(-1, 336).max(1) < 12
        strecken = laeufe(best > .93, 6 * FPS)
        lang = max(strecken, key=lambda s: s[1] - s[0]) if strecken else (0, 0)
        # Schnelle Schnitte (Zeitraffer in The Big Bang Theory) treffen nie genau dasselbe Bild. Laeuft die Musik durch, gehoeren
        # die gleichen Stuecke davor und danach zusammen
        t0, t1 = int(von * FPS) - ab, int(bis * FPS) - ab
        for x, y in strecken:
            if x >= t0 - 2 * FPS and y <= t1 + 2 * FPS and (best[x:y] > .93).sum() >= 1.5 * FPS and max(x - lang[1], lang[0] - y) <= 15 * FPS:
                lang = min(lang[0], x), max(lang[1], y)
        geflickt = lang not in strecken
        tafel = (ms[i]['bilder'][ab:ab + n].reshape(-1, 336) < 14).mean(1) > .9  # schwarz, hoechstens mit etwas Schrift
        a, b = lang
        if b - a >= 8 * FPS:
            weit = 8 if tafel[a:b].mean() > .7 else 3
            # dunkler Titel am Schluss (Condor): solange die Musik laeuft, gehoert er noch dazu
            if b < t1 - 3 * FPS and t1 - b <= 12 * FPS and tafel[b + FPS:t1].mean() >= .85:
                b, weit = t1, (t1 - lang[1]) / FPS + 1
            while b < len(tafel) and tafel[b] and b - lang[1] < weit * FPS:
                b += 1
            while a > 0 and schwarz[a - 1] and lang[0] - a < 3 * FPS:
                a -= 1
            if geflickt and t1 - b > 4 * FPS:
                b = t1  # nur einzelne Stuecke gleich (Bloodline: Namen ueber dunklem Meer): das Ende sagt dann die Musik
            neu = (ab + a) / FPS, (ab + b) / FPS
            # weit davor nur, wenn das Intro dadurch nicht laenger wird als sonst (gleiche Rueckblick-Szenen vor dem Intro)
            zu_lang = neu[0] < von - 10 and neu[1] - neu[0] > max(ueblich, bis - von) + 4
            # die Musik setzt manchmal erst spaeter ein: gleiche Bilder davor gehoeren noch zum Intro
            if -40 <= neu[0] - von <= 10 and abs(neu[1] - bis) <= 20 and not zu_lang:
                out.append(neu + (SICHER if len(paare) >= 2 else f[2], f[3] + ', gleiche Bilder in %d' % len(paare)))
                continue
        # Titel auf Schwarz: erst beim Schnitt beginnen, nicht schon in der Szene, in der die Musik einsetzt
        # Der Titel selbst kann gross und hell sein, darum zaehlt nur der Rand des Bildes
        b = ms[i]['bilder']
        dunkel = np.maximum(np.maximum(b[:, :3].max((1, 2)), b[:, 11:].max((1, 2))), np.maximum(b[:, :, :2].max((1, 2)), b[:, :, 22:].max((1, 2)))) < 14
        k, e = int(von * FPS), int(min(von + 8, bis - 3) * FPS)
        while k < e and not dunkel[k:k + 2 * FPS].all():
            k += 1
        von = max(von, k / FPS) if k < e else von
        z = int(bis * FPS)
        grund = f[3]
        if dunkel[int(von * FPS):z].mean() > .7:  # reine Titeltafel: bis genau zur naechsten Szene
            while z > 0 and not dunkel[z - 1] and bis * FPS - z < 4 * FPS:
                z -= 1
            while z < len(dunkel) and dunkel[z] and z - bis * FPS < 5 * FPS:
                z += 1
            bis, grund = z / FPS, grund + ', Titeltafel'
        out.append((von, bis, f[2], grund))
    return out


def intro_davor(ms, funde, weit=40, runden=3):
    """Wie intro_davor_einmal, aber so oft, wie es weiter zurueck geht (das Fenster reicht nur 40 Sekunden)"""
    jetzt = funde
    for _ in range(runden):
        neu = intro_davor_einmal(ms, jetzt, weit)
        if all((a and a[0]) == (b and b[0]) for a, b in zip(neu, jetzt)):
            break
        jetzt = neu
    # nicht laenger als die Intros sonst: davor koennen auch Rueckblick-Bilder liegen, die in anderen Folgen vorkommen
    laengen = [g[1] - g[0] for g in jetzt if g and g[2] == SICHER]
    ueblich = float(np.median(laengen)) if laengen else 0
    out = []
    for f, g in zip(funde, jetzt):
        if f and g and g[0] < f[0] and g[1] - g[0] <= max(ueblich + 4, f[1] - f[0]):
            f = (g[0], f[1], f[2], f[3] + ', davor schon gleiche Bilder')
        out.append(f)
    return out


def intro_davor_einmal(ms, funde, weit):
    """Beginnt das Intro mit Bildern, die in jeder Folge gleich sind, die Musik aber erst spaeter (z. B. Banshee): so weit
    zurueckgehen, wie die Bilder auch rund um das Intro von mindestens zwei anderen Folgen vorkommen, egal an welcher Stelle"""
    werte = [merkmale(m['bilder']) for m in ms]
    vorlagen = []
    for (v, gut), f in zip(werte, funde):
        if f and f[2] == SICHER:
            a, b = max(0, int((f[0] - weit) * FPS)), int(f[1] * FPS)
            vorlagen.append(v[a:b][gut[a:b]])
        else:
            vorlagen.append(None)
    if sum(x is not None and len(x) for x in vorlagen) < 3:
        return funde
    out = []
    for i, f in enumerate(funde):
        if not f or f[0] < 5:
            out.append(f)
            continue
        v, gut = werte[i]
        a = max(0, int((f[0] - weit) * FPS))
        k = int(f[0] * FPS)
        treffer = np.zeros(k - a, int)
        for j, w in enumerate(vorlagen):
            if j != i and w is not None and len(w):
                treffer += (v[a:k] @ w.T).max(1) > .95
        gleich = (treffer >= 2) & gut[a:k]
        # vom Intro aus rueckwaerts, solange hoechstens 3 Sekunden ohne Treffer dazwischen liegen
        beginn, luecke = k, 0
        for x in range(k - a - 1, -1, -1):
            luecke = 0 if gleich[x] else luecke + 1
            if luecke > 3 * FPS:
                break
            if gleich[x]:
                beginn = a + x
        schwarz = ms[i]['bilder'][max(0, beginn - 2 * FPS):beginn].reshape(-1, 336).max(1) < 12
        if len(schwarz) and schwarz.any():
            beginn -= len(schwarz) - int(np.argmax(schwarz))
        if k - beginn >= 3 * FPS and gleich[beginn - a:].sum() >= 3 * FPS:
            f = (beginn / FPS, f[1], f[2], f[3])
        out.append(f)
    return out


def intro_pruefen(ms, funde):
    """Gleiche Musik allein reicht nicht: kurze Stuecke kommen auch mitten in der Handlung immer wieder vor"""
    quote = sum(1 for f in funde if f and f[2] == SICHER) / len(ms)
    out = []
    for f in funde:
        if f and 'Bilder in' not in f[3] and 'Titeltafel' not in f[3]:
            if f[1] - f[0] < 20:
                f = None
            elif f[2] == SICHER and quote < .4 and len(ms) >= 4:
                f = (f[0], f[1], UNSICHER, f[3] + ', aber andere Bilder')
        out.append(f)
    return out


# ---------------------------------------------------------------- Rueckblick
def fuer_kartei(gut, weg):
    """Welche Bilder einer Folge spaeter in einem Rueckblick vorkommen koennen"""
    nimm = gut.copy()
    nimm[:15 * FPS] = False
    for s in weg:
        if s:
            nimm[int(s[0] * FPS):int(s[1] * FPS) + 1] = False
    return nimm


def merkmale(bilder):
    v = bilder[:, 2:12].reshape(len(bilder), -1).astype(np.float32)
    v -= v.mean(1, keepdims=True)
    gut = v.std(1) > 9  # dunkle und leere Bilder sagen nichts aus
    return v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-6), gut


def einzelne_werten(ms, funde):
    """Intros, die nur zu einer einzigen anderen Folge passen. Eine Titeltafel mit Schrift ist eines, gleiche Bilder nur, wenn es so lang ist
    wie die anderen der Staffel oder nur aus Tafeln besteht. Musik allein ist keines (Ozark), und kommt dieselbe Szene einmal mitten in der
    Folge und einmal gleich am Anfang, ist sie ein Stueck Rueckblick (Tracker)"""
    laengen = [f[1] - f[0] for f in funde if f and f[2] == SICHER]
    out = []
    for i, (m, f) in enumerate(zip(ms, funde)):
        if not f or f[2] != UNSICHER or len(ms) < 3:
            out.append(f)
            continue
        tafel, schrift = tafeln(m['bilder'][int(f[0] * FPS):int(f[1] * FPS)], False)
        if 'Titeltafel' in f[3]:
            f = f[:2] + (SICHER, f[3] + ' mit Schrift') if schrift.sum() >= 1.5 * FPS else f
        elif 'Bilder in' not in f[3]:
            f = None
        else:
            gleich = [g for j, g in enumerate(funde) if j != i and g and g[2] == UNSICHER and abs((g[1] - g[0]) - (f[1] - f[0])) <= 3]
            if any(min(f[0], g[0]) < 30 and max(f[0], g[0]) > 60 for g in gleich):
                f = None
            elif sum(abs(x - (f[1] - f[0])) <= 4 for x in laengen) >= 3:
                f = f[:2] + (SICHER, f[3] + ', so lang wie in der Staffel')
            elif len(tafel) and tafel.mean() >= .6:
                f = f[:2] + (SICHER, f[3] + ', nur Tafeln')
        out.append(f)
    return out


def fester_vorspann(ms, intros):
    """Folgen ohne Intro, die alle mit denselben Bildern beginnen (z. B. ein gesprochener Vorspann): das ist das Intro"""
    if len(ms) < 3:
        return intros
    n = 120 * FPS
    w = [tuple(x[:n] for x in merkmale(m['bilder'][:n])) for m in ms]
    out = []
    for i, f in enumerate(intros):
        if f and f[2] == SICHER:
            out.append(f)
            continue
        v, gut = w[i]
        treffer, titel = [], []
        for j in sorted((j for j in range(len(ms)) if j != i), key=lambda j: abs(j - i))[:4]:
            best = np.zeros(len(v), bool)
            for d in range(-2 * FPS, 2 * FPS + 1):
                a, b = max(0, -d), min(len(v), len(w[j][0]) - d)
                x = np.zeros(len(v), bool)
                x[a:b] = ((v[a:b] * w[j][0][a + d:b + d]).sum(1) > .92) & gut[a:b] & w[j][1][a + d:b + d]
                if x.sum() > best.sum():
                    best = x
            s = [s for s in laeufe(best, 6 * FPS) if s[0] <= 12 * FPS]
            if s and best[s[0][0]:s[0][1]].sum() >= 10 * FPS:
                treffer.append(s[0][1] / FPS)
            elif s and s[0][1] >= 8 * FPS and best[s[0][0]:s[0][1]].sum() >= 3 * FPS:
                titel.append(s[0][1] / FPS)  # laenger als ein Senderlogo: der Titel der Serie
        for liste, wort in ((treffer, 'gleicher Beginn'), (titel, 'Titel am Anfang, gleich')):
            ende, k = haeufung(liste, 3)
            if k >= 2:
                # Eine Texttafel gleich danach gehoert noch dazu, bis zur ersten Szene
                b = ms[i]['bilder'][:n].reshape(-1, 336)
                tafel = (b < np.median(b, 1)[:, None] + 10).mean(1) > .8
                tafel &= np.median(b, 1) < 24
                z = int(ende * FPS)
                while z < len(b) and z < ende * FPS + 18 * FPS and tafel[z:z + 2].any():
                    z += 1
                f = (0.0, z / FPS, SICHER, wort + ' in %d anderen Folgen' % k)
                break
        out.append(f)
    # Faengt die erste Szene dunkel an, laeuft die Texttafel scheinbar zu lang: dann gilt, was in der Staffel ueblich ist
    for wort in ('gleicher Beginn', 'Titel am Anfang'):
        ende = sorted(f[1] for f in out if f and f[3].startswith(wort))
        if len(ende) >= 4:
            mitte = ende[len(ende) // 2]
            out = [(f[0], mitte) + f[2:] if f and f[3].startswith(wort) and f[1] > mitte + 6 else f for f in out]
    return out


def rueckblick_tafel(m, v, gut, kartei, weg, vorn=0):
    """Schnelle Rueckblicke: vor einer schwarzen Stelle viele bekannte Bilder, danach ploetzlich keine mehr.
    Rueckgabe ((Ende, Anteil davor, Anteil danach, Zahl der bekannten Bilder, Beginn) oder None, bekannte Bilder)"""
    n = 400 * FPS
    v, gut, b = v[:n], gut[:n].copy(), m['bilder'][:n]
    for s in weg:
        gut[int(s[0] * FPS):int(s[1] * FPS) + 1] = False
    if not kartei or len(v) < n:
        return None, np.zeros(n, bool)
    bekannt = np.zeros(n, bool)
    for w in kartei:
        if len(w):
            bekannt |= (v @ w.T).max(1) > .92
    bekannt &= gut
    start = max(15 * FPS, vorn)  # davor liegen Senderlogo und Titel oder der ganze Vorspann
    schwarz = (b.reshape(n, -1) < 14).mean(1) > .9
    best = None
    for a, c in laeufe(schwarz, 1):
        if c - a < 2 or not start + 10 * FPS <= a <= 300 * FPS or gut[start:a].sum() < 20 or gut[c:c + 50 * FPS].sum() < 10 * FPS:
            continue
        if langes_loch(bekannt, a, start):
            continue
        davor, nah = bekannt[start:a].sum() / gut[start:a].sum(), bekannt[max(start, a - 25 * FPS):a].mean()
        danach = bekannt[c:c + 50 * FPS].sum() / gut[c:c + 50 * FPS].sum()
        if nah >= .1 and bekannt[start:start + 25 * FPS].any() and (best is None or davor - danach > best[1] - best[2]):
            best = ((c - 1) / FPS, float(davor), float(danach), int(bekannt[start:a].sum()), a)
    return best, bekannt


def texttafel(ms, out, tafeln, bekannte):
    """Manche Serie beendet jeden Rueckblick mit derselben Texttafel ("The following takes place ..."). Aus den sicheren Folgen
    gelernt, zeigt sie in jeder Folge das genaue Ende: dort, wo der Text erscheint."""
    def schrift(b):  # Text auf Schwarz: fast alles gleich dunkel, wenige hellere Stellen
        grund = np.median(b, 1)
        heller = b > grund[:, None] + 8
        return (grund < 24) & (heller.mean(1) > .01) & (heller.mean(1) < .25) & (b.max(1) > 18)

    def norm(b):
        b = b.astype(np.float32) - b.mean(1, keepdims=True)
        return b / (np.linalg.norm(b, axis=1, keepdims=True) + 1e-6)
    muster = []
    for m, f, t in zip(ms, out, tafeln):
        if t and f and f[2] == SICHER and abs(f[1] - t[0]) < 1:
            b = m['bilder'][t[4]:int(t[0] * FPS) + 1].reshape(-1, 336)
            b = b[schrift(b)]
            if len(b) >= 2 * FPS:
                w = norm(b).mean(0)
                muster.append(w / np.linalg.norm(w))
    if len(muster) < 3:
        return out
    muster = np.array(muster)
    gleich = (muster @ muster.T > .85).sum(1)
    bestes = int(np.argmax(gleich))
    if gleich[bestes] < max(3, .6 * len(muster)):
        return out
    vorlage = muster[(muster @ muster[bestes]) > .85].mean(0)
    vorlage /= np.linalg.norm(vorlage)
    neu = []
    for m, f, bek in zip(ms, out, bekannte):
        b = m['bilder'][:300 * FPS].reshape(-1, 336)
        strecken = [s for s in laeufe((norm(b) @ vorlage > .88) & schrift(b), 2) if s[0] >= 20 * FPS and s[1] - s[0] >= 1.5 * FPS]
        if len(strecken) == 1 and (f or bek[15 * FPS:strecken[0][0]].sum() >= 10):
            f = (0.0, strecken[0][0] / FPS, SICHER, 'endet mit der Texttafel wie in der Staffel')
        neu.append(f)
    return neu


def anderswo(v, gut, kartei):
    """Die Kartei ohne Dateien, die dieselbe Folge zeigen: manche liegt doppelt da, einmal auch in der vorigen Staffel gezaehlt
    (z. B. Body of Proof). Sonst saehe jede Szene wie ein Rueckblick aus."""
    probe = np.arange(300 * FPS, min(len(v), 1500 * FPS), 5 * FPS)
    probe = probe[gut[probe]]
    if len(probe) < 40:
        return kartei
    return [w for w in kartei if not len(w) or ((v[probe] @ w.T).max(1) > .955).mean() < .4]


def langes_loch(bekannt, a, start, mind=45):
    """Lange kommt nichts Bekanntes und dann nur noch wenig: dort war der Rueckblick schon zu Ende"""
    idx = start + np.where(bekannt[start:a])[0]
    for k in np.where(np.diff(idx) >= mind * FPS)[0]:
        if len(idx) - k - 1 < .25 * len(idx):
            return True
    return False


def deutliches_ende(f, v, gut, kartei, intro):
    """Bis zum Ende viele bekannte Bilder, in der Minute danach (hinter dem Intro) praktisch keine mehr"""
    a = int(f[1] * FPS)
    b = int(intro[1] * FPS) if intro and -3 <= intro[0] - f[1] <= 10 else a
    teile = []
    vorn = int(intro[1] * FPS) if intro and intro[0] <= 5 and intro[1] <= f[1] - 10 else 3 * FPS
    for x, y in ((vorn, a), (b + 2 * FPS, b + 62 * FPS)):
        if gut[x:y].sum() < 10 * FPS:
            return False
        t = np.zeros(len(v[x:y]), bool)
        for w in kartei:
            if len(w):
                t |= (v[x:y] @ w.T).max(1) > .955
        teile.append((t & gut[x:y]).sum() / gut[x:y].sum())
    return bool(teile[0] >= .3 and teile[1] <= .03)


def aufwerten(out, intros, deutlich):
    """Einzeln waeren diese Rueckblicke nur wahrscheinlich, aber die ganze Staffel macht es gleich"""
    def vor_intro(f, t):
        return bool(f and t and t[2] == SICHER and t[1] - t[0] >= 20 and -3 <= t[0] - f[1] <= 10)
    passt = [vor_intro(f, t) for f, t in zip(out, intros)]
    for liste, wort in ((passt, ', endet wie in der Staffel direkt vor dem Intro'), (deutlich, ', danach keine mehr, wie in der Staffel')):
        if sum(liste) >= 4 and sum(liste) >= .5 * len(out):
            out = [f[:2] + (SICHER, f[3] + wort) if f and f[2] == MITTEL and w else f for f, w in zip(out, liste)]
    return out


def tafeln_werten(out, tafeln):
    sicher = [t[0] for t in tafeln if t and t[1] - t[2] >= .25 and t[2] <= .1 and t[3] >= 24]
    neu = []
    for f, t in zip(out, tafeln):
        if t and t[2] <= .1:
            stark = t[1] - t[2] >= .25 and t[3] >= 24
            wie_andere = t[1] - t[2] >= .12 and t[3] >= 20 and sum(abs(t[0] - x) <= 20 for x in sicher) >= 2
            if (stark or wie_andere) and (not f or f[2] != SICHER or -3 < t[0] - f[1] < 15):
                f = (0.0, t[0], SICHER, '%d %% bekannte Bilder, nach dem Schwarz keine mehr' % round(100 * t[1]))
        neu.append(f)
    return neu


def fundstellen(v, gut, kartei, von, bis, gleich=.955):
    """Aus wie vielen verschiedenen Stellen frueherer Folgen stammen die Bilder zwischen von und bis (Bildnummern)? Ein Rueckblick
    springt alle paar Sekunden woanders hin. Eine wiederholte Szene, ein Logo oder ein Vorspann kommt aus einer einzigen"""
    n = bis - von
    best, wo = np.full(n, gleich), np.full((n, 2), -1)
    for j, w in enumerate(kartei):
        if len(w):
            t = v[von:bis] @ w.T
            k = t.argmax(1)
            x = t[np.arange(n), k]
            besser = x > best
            best[besser] = x[besser]
            wo[besser, 0], wo[besser, 1] = j, k[besser]
    stellen, lauf = [], []
    for x in range(n + 1):
        ok = x < n and gut[von + x] and wo[x, 0] >= 0
        if ok and lauf and wo[x, 0] == lauf[-1][0] and abs(wo[x, 1] - lauf[-1][1]) <= 6:
            lauf.append(tuple(wo[x]))
            continue
        if len(lauf) >= 2 and not any(j == lauf[0][0] and abs(k - lauf[0][1]) < 20 * FPS for j, k in stellen):
            stellen.append(lauf[0])
        lauf = [tuple(wo[x])] if ok else lauf if x < n and not gut[von + x] else []
    return len(stellen)


EINE_SZENE = ', nur eine Szene'


def rueckblick(ms, intros, abspaenne, davor=(), gleich=.955, frueher=99):
    """Bilder vom Anfang, die schon in frueheren Folgen der Staffel zu sehen waren"""
    out, kartei, anteile, quoten, tafeln, bekannte, stellen = [], [], [], [], [], [], []
    zahl = []
    for m, z in davor:
        v, gut = merkmale(m['bilder'])
        kartei.append(v[fuer_kartei(gut, (z.get('Intro'), z.get('Outro')))])
    for i, m in enumerate(ms):
        v, gut = merkmale(m['bilder'])
        grenze = 240
        if intros[i] and intros[i][2] != UNSICHER and intros[i][0] > 8:
            grenze = min(grenze, intros[i][0])
        n = int(grenze * FPS)
        treffer = np.zeros(min(n, len(v)), bool)
        fremde = anderswo(v, gut, kartei[-frueher:])
        for w in fremde:
            treffer |= (v[:n] @ w.T).max(1) > gleich
        treffer &= gut[:n]
        treffer[:3 * FPS] = False
        m['gesehen'] = (treffer, gut[:n])
        fund = None
        # Erst der Vorspann, gleich danach der Rueckblick (Homeland): die Suche beginnt dahinter neu
        t = intros[i]
        vorn = int(t[1] * FPS) if t and t[2] == SICHER and t[0] <= 5 and t[1] - t[0] >= 20 else 0
        strecken, mind = [x for x in laeufe(treffer, 20 * FPS)[:1] if x[0] <= 25 * FPS], .3
        if not strecken and vorn:
            mind = .5  # das immer gleiche Studio bringt es auf ein Drittel (The Grand Tour)
            dahinter = treffer.copy()
            dahinter[:vorn] = False
            strecken = [x for x in laeufe(dahinter, 20 * FPS)[:1] if x[0] <= vorn + 25 * FPS]
        if strecken:
            von, bis = strecken[0]
            bis = bis_zum_schwarz(m, treffer, bis)
            anteil = treffer[von:bis].sum() / max(1, gut[von:bis].sum())
            if bis - von >= 10 * FPS and treffer[von:bis].sum() >= 6 * FPS and anteil >= mind:
                fund = (0.0, bis / FPS, SICHER if anteil >= .75 and bis - von >= 15 * FPS else MITTEL,
                        '%d %% der Bilder aus früheren Folgen' % round(100 * anteil))
        zahl.append(fundstellen(v, gut, fremde, von, bis) if fund and fund[2] == MITTEL else 0)
        out.append(fund)
        anteile.append(anteil if fund else 0)
        tafel, b = rueckblick_tafel(m, v, gut, fremde, [s for s in (intros[i],) if s])
        if not tafel and vorn:
            tafel, b = rueckblick_tafel(m, v, gut, fremde, [intros[i]], vorn)
            tafel = tafel if tafel and tafel[1] >= .5 else None
        tafeln.append(tafel)
        bekannte.append(b)
        stellen.append((v[:400 * FPS], gut[:400 * FPS], fremde))
        ab15 = slice(max(15 * FPS, vorn), max(15 * FPS, vorn) + 45 * FPS)
        quoten.append(float(treffer[ab15].sum() / gut[ab15].sum()) if kartei and len(treffer) >= ab15.stop and gut[ab15].sum() > 20 * FPS else None)
        # Vorspann, Intro und Abspann dieser Folge gehoeren nicht in die Kartei
        kartei.append(v[fuer_kartei(gut, (intros[i], abspaenne[i]))])
    out = texttafel(ms, tafeln_werten(out, tafeln), tafeln, bekannte)
    out = aufwerten(out, intros, [bool(f) and deutliches_ende(f, *s, t) for f, s, t in zip(out, stellen, intros)])
    # Aus mehreren Stellen zusammengeschnitten: das ist einer, auch wenn die Serie sonst keine hat
    out = [f[:2] + (SICHER, f[3] + ' aus %d Stellen' % n) if f and f[2] == MITTEL and n >= (3 if f[1] <= 80 else f[1] / 12) else f for f, n in zip(out, zahl)]
    # Serien schneiden ihre Rueckblicke meist gleich lang: passt die Laenge zu mehreren sicheren, ist es einer
    sicher = [f[1] for f in out if f and f[2] == SICHER]
    out = [(f[0], f[1], SICHER, f[3] + ', passt zur Staffel') if f and f[2] == MITTEL and (
        sum(abs(f[1] - x) <= 12 for x in sicher) >= max(2, .15 * len(ms)) or (q >= .55 and len(sicher) >= 2 and f[1] <= max(sicher) + 15)) else f
            for f, q in zip(out, anteile)]
    # Nur eine oder zwei Stellen von frueher: die Folge wiederholt bloss eine Szene (Dark, Berlin). Sagt auch Jellyfin nichts anderes,
    # faellt sie in zweite_meinung weg
    return [f[:3] + (f[3] + EINE_SZENE,) if f and f[2] == MITTEL and 1 <= n <= 2 and 'Bilder aus' in f[3] else f for f, n in zip(out, zahl)], quoten


def bis_zum_schwarz(m, treffer, bis):
    """Das Ende des Rueckblicks liegt meist an einem Schwarzbild: vereinzelte Zufallstreffer danach weglassen, ein paar neue
    Bilder davor mitnehmen"""
    schwarz = (m['bilder'][:len(treffer)].reshape(-1, 336) < 14).mean(1) > .95
    idx = np.where(treffer[:bis])[0]
    for a, b in zip(idx[:-1], idx[1:]):
        dunkel = np.where(schwarz[a:b])[0]
        if b - a > 8 * FPS and len(dunkel) and a >= 20 * FPS and treffer[b:bis].sum() < 4:
            return int(a + dunkel[0])
    dunkel = np.where(schwarz[bis:bis + 4 * FPS])[0]
    return int(bis + dunkel[0]) if len(dunkel) else bis


def geht_weiter(m, r, t):
    """Beginnt der Rueckblick r mit dem Vorspann t und zeigt danach noch mindestens 10 s lang viele bekannte Bilder?"""
    if not r or not t or 'gesehen' not in m or t[0] > 5 or r[1] - t[1] < 10:
        return False
    treffer, gut = (x[int(t[1] * FPS):int(r[1] * FPS)] for x in m['gesehen'])
    return bool(gut.sum() >= 5 * FPS and treffer.sum() >= .35 * gut.sum())


def bis_schwarz(m, t, hoechstens=20):
    k = int(round(t[1] * FPS))
    schwarz = np.where((m['bilder'][k + 2 * FPS:k + hoechstens * FPS].reshape(-1, 336) < 14).mean(1) > .95)[0]
    return (t[0], (k + 2 * FPS + int(schwarz[0])) / FPS) + tuple(t[2:]) if len(schwarz) else t


def staffel(ms, davor=()):
    """Alle Folgen einer Staffel in richtiger Reihenfolge -> je Folge {art: (von, bis, sicherheit, grund)}
    davor: die letzten Folgen der vorigen Staffel als [(messung, {art: (von, bis)})], nur als Hilfe"""
    ab = benannt(ms, 'Outro', vor_tafeln(ms, abspann(ms)))
    erst = intro_pruefen(ms, intro_genau(ms, intro(ms)))  # nur belegte Intros taugen als Vorlage
    inn = intro_nachsuchen(ms, erst, davor)
    reste = [m['dauer'] - z['Outro'][0] for m, z in davor if 'Outro' in z]
    ab = [(a[0], a[1], SICHER, a[3] + ', wie in der vorigen Staffel') if a and a[2] == MITTEL and
          sum(abs(m['dauer'] - a[0] - x) <= 10 for x in reste) >= 2 else a for m, a in zip(ms, ab)]
    hilfe = [(m, z['Intro'] + (SICHER, '')) for m, z in davor if 'Intro' in z][-4:]
    genau = intro_genau(ms + [m for m, _ in hilfe], inn + [f for _, f in hilfe])[:len(ms)]
    inn = intro_pruefen(ms, [f if f is a else g for f, a, g in zip(inn, erst, genau)])
    inn = benannt(ms, 'Intro', einzelne_werten(ms, intro_davor(ms, inn)))
    fest = fester_vorspann(ms, inn)
    rb, quoten = rueckblick(ms, fest, ab, davor)
    rb = benannt(ms, 'Recap', rb)
    # Erst ein fester Vorspann, gleich danach der Rueckblick (z. B. Arrow): dann sind auch nach dem Vorspann noch viele Bilder bekannt
    echt = [geht_weiter(m, r, t) for m, r, t in zip(ms, rb, fest)]
    if sum(w and r[2] == SICHER for w, r in zip(echt, rb)) >= 4:
        rb = [r[:2] + (SICHER, r[3] + ', nach dem Vorspann wie in der Staffel') if w and r[2] == MITTEL else r for w, r in zip(echt, rb)]
    # Was in jeder Folge gleich am Anfang steht, ist kein Rueckblick
    rb = [None if r and t and not w and t is not alt and r[1] <= t[1] + 8 else r for r, t, alt, w in zip(rb, fest, inn, echt)]
    # Ein Vorspann gleich am Beginn sieht wie ein Rueckblick aus, weil es ihn in jeder Folge gibt
    rb = [None if r and t and not w and t[2] != UNSICHER and min(r[1], t[1]) - t[0] > .5 * (r[1] - r[0]) else r for r, t, w in zip(rb, fest, echt)]
    # Beginnt nach dem Titel gleich der Rueckblick, deckt der ihn mit ab
    deckt = [bool(r and t and t[0] <= 5 and r[0] <= t[0] and r[1] > t[1] and r[2] == SICHER and (w or t[3].startswith('Titel am Anfang'))) for r, t, w in zip(rb, fest, echt)]
    fest = [None if d else t for d, t in zip(deckt, fest)]
    if sum(deckt) >= 4:  # Folgen dieser Serie ohne Rueckblick: der Vorspann geht bis zum naechsten Schwarz
        fest = [bis_schwarz(m, t) if t and t[0] <= 5 and not r and not t[3].startswith('Titel') else t for m, t, r in zip(ms, fest, rb)]
    # quote: Anteil der Bilder vom Anfang, die es frueher schon gab (None = nicht zu sagen)
    ab = [(a[0], m.get('angabe', m['dauer'])) + tuple(a[2:]) if a and a[1] >= m['dauer'] - 1 else a for m, a in zip(ms, ab)]
    return [dict({k: v for k, v in (('Recap', r), ('Intro', t), ('Outro', a)) if v}, quote=q, deckt=d) for r, t, a, q, d in zip(rb, fest, ab, quoten, deckt)]


# ---------------------------------------------------------------- Schrift auf gleichmaessigem Grund, ohne Vorlagen aus der Staffel
def tafeln(b, streng=True):
    """Je Bild: (gleichmaessiger dunkler Grund, darauf Schrift). Jede Zeile zaehlt gegen ihren eigenen Rand, denn das Verkleinern
    macht aus Schwarz oben 3 und unten 0. Der Grund darf auch grau sein (Chicago Fire: Schwarz ist dort 16). Dunkle Szenen
    haben nie ueberall denselben Grund. streng=False: auch leicht verlaufender Grund (Harrow)"""
    if not len(b):
        return np.zeros(0, bool), np.zeros(0, bool)
    b, spiel = b.astype(int), 1 if streng else 4
    rand = b[:, :, [0, 1, 22, 23]]
    grund = np.sort(rand, 2)[:, :, 1:3].mean(2)
    glatt = (abs(b - grund[:, :, None]) <= spiel).mean((1, 2))
    aussen = (abs(rand - grund[:, :, None]) <= spiel).mean((1, 2))
    tafel = (glatt >= .5) & (aussen >= .95) & (grund.max(1) <= 60) & (np.ptp(grund, axis=1) <= 6 + spiel)
    return tafel, tafel & ((b - grund[:, :, None]).max((1, 2)) > 8)


def bildwechsel(b, i):
    """Wechselt um Bild i herum die Einstellung? Sonst ist die Tafel nur eine ruhige dunkle Szene, die schon laenger laeuft"""
    x, y = b[max(0, i - 4)].astype(float).ravel(), b[min(len(b) - 1, i + 3)].astype(float).ravel()
    return bool(x.std() < 2 or y.std() < 1 or np.corrcoef(x, y)[0, 1] < .7)


def schrift_laeuft(m, a, b, streng=True, gleich=.75):
    """Laeuft zwischen a und b schon der Abspann? Durchgehend Tafeln, und die Schrift darauf wechselt. Bleibt sie gleich, ist es
    eher ein ruhiges Schlussbild (Gesicht im Dunkeln) oder nur der Titel. Grosse helle Flaechen sind keine Schrift"""
    teil = m['bilder'][int((a + 1) * FPS):max(int((a + 1) * FPS) + 1, int(b * FPS))]
    tafel, schrift = tafeln(teil, streng)
    if not len(tafel) or tafel.mean() < .9 or schrift.mean() < .25 or schrift.sum() < 2 * FPS or not bildwechsel(m['bilder'], int(a * FPS)):
        return False
    text = teil[schrift].reshape(-1, 336).astype(float)
    hell = text.max(1)
    if np.median(hell) > 130:
        return False
    text = text[hell >= .6 * np.median(hell)]  # beim Ausblenden wird jedes Bild anders
    v = text - text.mean(1, keepdims=True)
    v /= np.maximum(1e-9, np.linalg.norm(v, axis=1, keepdims=True))
    return bool((v @ v[len(v) // 2] < gleich).sum() >= (2 if streng else 1) * FPS)


def tafel_beginn(m, t, streng=True, gleich=.7, weit=150):
    """Von t rueckwaerts bis dorthin, wo die durchgehenden Tafeln beginnen. None, wenn davor keine Schrift laeuft"""
    i, a = int(t * FPS), max(0, int((t - weit) * FPS))
    tafel, _ = tafeln(m['bilder'][a:i + 1], streng)
    beginn, luecke = len(tafel), 0
    for x in range(len(tafel) - 1, -1, -1):
        luecke = 0 if tafel[x] else luecke + 1
        if luecke > FPS:
            break
        if tafel[x]:
            beginn = x
    von = (a + beginn) / FPS
    return von if beginn and t - von > 3 and schrift_laeuft(m, von, t, streng, gleich) else None


def vor_tafeln(ms, funde):
    """Beginnt der Abspann laut den gleichen Bildern der Staffel mitten in der Schrift, geht er bis zur ersten Tafel zurueck.
    Bei verlaufendem Grund nur, wenn es in mindestens drei Folgen so ist: dort sieht eine dunkle Szene aehnlich aus"""
    genau = [tafel_beginn(m, f[0]) if f else None for m, f in zip(ms, funde)]
    grob = [tafel_beginn(m, f[0], False, .85) if f and g is None else None for m, f, g in zip(ms, funde, genau)]
    viele = sum(x is not None for x in grob) >= 3
    rest, n = haeufung([m['dauer'] - f[0] for m, f in zip(ms, funde) if f], 5)
    fest = n >= 5 and n >= .6 * len(ms) and sum(x is not None for x in genau) + (sum(x is not None for x in grob) if viele else 0) < 3
    out = []
    for m, f, g, h in zip(ms, funde, genau, grob):
        von = g if g is not None else h if viele else None
        if von is not None and fest and f[0] - von > 20 and abs(m['dauer'] - f[0] - rest) <= 6:
            von = None  # passt schon genau zur Staffel, davor war es nur eine dunkle Szene (Lost)
        out.append((von, f[1], f[2], f[3] + ', davor läuft schon Schrift') if von is not None else f)
    return out


def ausschnitt(m, von, n):
    """n kleine Bilder ab Sekunde von, None wenn es dort nicht genug gibt"""
    k = int(round(von * FPS))
    b = m['bilder'][max(0, k):max(0, k) + n]
    return b.reshape(len(b), -1).astype(np.float32) if k >= -2 and len(b) == n else None


def abstand(m, von, n, vorlagen):
    """Wie verschieden sind die Bilder ab von von den drei aehnlichsten Vorlagen? Ein Bild Versatz ist erlaubt."""
    best = []
    for v in vorlagen:
        w = [float(np.abs(a - v).mean()) for a in (ausschnitt(m, von + d / FPS, n) for d in (-1, 0, 1)) if a is not None]
        if w:
            best.append(min(w))
    return float(np.mean(sorted(best)[:3])) if len(best) >= 3 else None


def schiedsrichter(m, art, wir, jf, vorlagen):
    """Welche der beiden Zeiten zeigt die richtigen Bilder? Rueckgabe: ('wir'|'jellyfin'|None, klar?)
    vorlagen: [(messung, (von, bis))] sichere Funde der anderen Folgen"""
    if art == 'Recap':
        # gehoert das Stueck zwischen den beiden Enden noch zum Rueckblick? Dann kamen seine Bilder schon in frueheren Folgen vor
        if 'Texttafel' in wir[3]:
            return 'wir', True  # die Tafel am Ende jedes Rueckblicks dieser Serie ist eindeutig
        if 'gesehen' not in m or abs(wir[1] - jf[1]) <= 3:
            return None, False
        treffer, gut = m['gesehen']
        a, b = sorted((wir[1], jf[1]))
        teil = slice(int(a * FPS), int(b * FPS))
        dunkel = m['bilder'][teil].reshape(-1, 336).max(1) < 12
        if b - a <= 15 and len(dunkel) and dunkel[2:].mean() >= .8:
            return ('wir' if wir[1] > jf[1] else 'jellyfin'), True  # nur Schwarz dazwischen: das gehoert noch dazu, danach beginnt die Folge
        # Hoechstens noch ein Rest der letzten Szene, dann bis zu unserem Ende nur Schwarz oder eine Titelkarte: danach beginnt die Folge
        karte = tafeln(m['bilder'][teil], False)[0]
        if wir[1] > jf[1] and b - a <= 20 and len(karte) > FPS and karte[-FPS:].all():
            rest = len(karte) - next((x for x, k in enumerate(karte[::-1]) if not k), len(karte))
            if rest <= 8 * FPS:
                return 'wir', True
        # Jellyfin hoert am Schwarz auf und bis zu unserem Ende kommt lange nichts Bekanntes mehr: dort laeuft schon die neue Folge,
        # auch wenn sie so dunkel ist, dass ihre Bilder nicht zaehlen (Citadel S02E05)
        um = m['bilder'][max(0, int((a - 1) * FPS)):int((a + 3) * FPS)].reshape(-1, 336).max(1) < 12
        if jf[1] < wir[1] - 15 and um.sum() >= 3 and not treffer[int((a + 2) * FPS):int(b * FPS)].any():
            return 'jellyfin', True
        if b * FPS > len(gut) + 2 or gut[teil].sum() < 2 * FPS:
            return None, False
        q = treffer[teil].sum() / gut[teil].sum()
        laenger, kuerzer = ('wir', 'jellyfin') if wir[1] > jf[1] else ('jellyfin', 'wir')
        # Auch im Rueckblick sind manche Bilder neu. Gegen das laengere Stueck spricht nur, wenn kurz vorher noch fast alles bekannt war
        vor = slice(max(0, int((a - 15) * FPS)), int(a * FPS))
        davor = treffer[vor].sum() / max(1, gut[vor].sum())
        # Das laengere Stueck hoert am Schwarz auf und besteht zu einem guten Teil aus bekannten Bildern
        schluss = m['bilder'][max(0, int((b - 2) * FPS)):int((b + 2) * FPS)].reshape(-1, 336).max(1) < 14
        if q >= .3 and schluss.sum() >= 2 and b - a >= 4:
            return laenger, True
        return (laenger if q >= .3 else kuerzer), bool(q >= .6 or (q <= .1 and davor >= .6 and gut[teil].sum() >= 6 * FPS))
    werte = []
    for z in (wir, jf):
        if art == 'Outro':
            n = 8 * FPS
            werte.append(abstand(m, z[0], n, [v for v in (ausschnitt(x, y[0], n) for x, y in vorlagen) if v is not None]))
        else:
            n = int(min(6, z[1] - z[0]) * FPS)
            beginn = abstand(m, z[0], n, [v for v in (ausschnitt(x, y[0], n) for x, y in vorlagen) if v is not None])
            ende = abstand(m, z[1] - n / FPS, n, [v for v in (ausschnitt(x, y[1] - n / FPS, n) for x, y in vorlagen) if v is not None])
            werte.append(None if beginn is None or ende is None else (beginn + ende) / 2)
    if None in werte:
        return None, False
    a, b = werte
    return ('wir' if a <= b else 'jellyfin'), min(a, b) < .6 * max(a, b) and abs(a - b) >= 1.5 and min(a, b) < 15


def nur_tafeln(m, a, b):
    """Zwischen a und b nur Schwarz oder Tafeln, und bei a endet die Szene: wer erst bei b beginnt, laesst den Anfang weg"""
    bild = m['bilder']
    zwischen, davor = tafeln(bild[int((a + 1) * FPS):int(b * FPS)])[0], tafeln(bild[max(0, int((a - 6) * FPS)):int((a - .5) * FPS)])[0]
    return bool(len(zwischen) and len(davor) and zwischen.mean() >= .9 and davor.mean() <= .5 and bildwechsel(bild, int(a * FPS)))


def gleicher_schluss(ms, i, a, b):
    """Sind die Bilder von a bis b in mindestens zwei anderen Folgen gleich weit vor dem Ende dieselben, und das schon ab a?
    Dann laeuft dort der Abspann, auch wenn seine Schrift ueber Bildern steht (Downhill Skiers)"""
    def teil(m, rest, n):
        k = int((m['dauer'] - rest) * FPS)
        return merkmale(m['bilder'][k:k + n]) if 0 <= k < len(m['bilder']) and n > 0 else (np.zeros((0, 240), np.float32), np.zeros(0, bool))
    m, rest, n = ms[i], ms[i]['dauer'] - a, int((b - a) * FPS)
    v, gut = teil(m, rest, n)
    if not len(v):
        return False
    folgen = 0
    for j, x in enumerate(ms):
        if j == i:
            continue
        best = np.zeros(len(v), bool)
        for d in range(-2 * FPS, 2 * FPS + 1):
            w, g = teil(x, rest - d / FPS, n)
            if len(w) == len(v):
                t = ((v * w).sum(1) > .93) & gut & g
                best = t if t.sum() > best.sum() else best
        anfang = slice(0, 15 * FPS)
        folgen += bool(best.sum() >= max(5 * FPS, .3 * gut.sum()) and best[anfang].sum() >= .35 * max(FPS * 4, gut[anfang].sum()))
    return folgen >= 2


def schwarz_bei(m, t):
    """Beginnt bei t eine Schwarzblende von mindestens anderthalb Sekunden, und davor war noch ein Bild?"""
    hell = m['bilder'][max(0, int((t - 4) * FPS)):int((t + 3) * FPS)].reshape(-1, 336).max(1)
    vorn = min(len(hell), 3 * FPS)
    return bool(len(hell) > 3 * FPS and (hell[vorn:] < 14).sum() >= 1.5 * FPS and (hell[:vorn] > 30).any())


def beginnt_schwarz(m, a, b):
    """Bei a wird es ganz schwarz, danach kommen bis b nur noch Tafeln: dort ist die Folge zu Ende"""
    tafel, schrift = tafeln(m['bilder'][int((a + .5) * FPS):int((a + 2.5) * FPS)])
    return bool(len(tafel) and tafel.all() and not schrift.any() and nur_tafeln(m, a, b))


def tafeln_wie_andere(ms, jf, funde, i, a, b):
    """Zwischen a und b liegen nur Tafeln (Riverdale: der Titel), und in mindestens zwei anderen Folgen ist es genauso"""
    def fall(k, x, y):
        m = ms[k]
        teil = m['bilder'][int((x + 1) * FPS):int(y * FPS)]
        zwischen, _ = tafeln(teil, False)
        if len(teil) and np.median(teil.reshape(len(teil), -1).max(1)) > 130:
            return False  # helles Schlussbild vor Schwarz, keine Schrift
        return bool(len(zwischen) and zwischen.mean() >= .9 and bildwechsel(m['bilder'], int(x * FPS)))
    if not fall(i, a, b):
        return False
    n = 0
    for k, (x, j) in enumerate(zip(funde, jf)):
        if k != i and 'Outro' in x and 'Outro' in j and abs(x['Outro'][0] - j['Outro'][0] - (b - a)) <= 2.5:
            n += fall(k, j['Outro'][0], x['Outro'][0])
    return n >= 2


def titel_vor_abspann(ms, i, a, b):
    """Kurz vor unserem Beginn nur Schwarz und dieselbe Titelkarte wie in anderen Folgen (SEAL Team, Under the Dome)"""
    if b - a > 15:
        return False
    m, n = ms[i], int((b - a) * FPS)
    k = int(a * FPS)
    v, gut = merkmale(m['bilder'][k:k + n])
    dunkel = tafeln(m['bilder'][k:k + n], False)[0]
    folgen = 0
    for j, x in enumerate(ms):
        if j == i or folgen >= 2:
            continue
        best = np.zeros(len(v), bool)
        for d in range(-4 * FPS, 4 * FPS + 1):
            q = int((x['dauer'] - (m['dauer'] - a)) * FPS) + d
            if q < 0 or q + n > len(x['bilder']):
                continue
            w, g = merkmale(x['bilder'][q:q + n])
            t = ((v * w).sum(1) > .93) & gut & g if len(w) == len(v) else best
            best = t if t.sum() > best.sum() else best
        folgen += bool(best.sum() >= 1.5 * FPS and (best | dunkel)[FPS:].mean() >= .8)
    return folgen >= 2


def gleiche_schlussmusik(ms, i, a, b):
    """Laeuft von a bis b dieselbe Musik wie in mindestens zwei anderen Folgen gleich weit vor dem Ende? Erst ab 25 Sekunden:
    kurz vor dem Abspann beginnt die Musik oft schon in der letzten Szene (Profiling Paris)"""
    if b - a < 25:
        return False
    def ton(m, von, bis):
        return m['ton'][max(0, int(von / ITEM)):int(bis / ITEM)].astype(np.uint32)
    m, folgen = ms[i], 0
    x = ton(m, a + 2, b)
    if len(x) < 50:
        return False
    for j, y in enumerate(ms):
        if j == i or folgen >= 2:
            continue
        t = y['dauer'] - (m['dauer'] - a)
        w = ton(y, t + 2 - 6, t + (b - a) + 6)
        for d in range(0, len(w) - len(x) + 1):
            fehler = np.unpackbits((x ^ w[d:d + len(x)]).view(np.uint8)).reshape(len(x), 32).sum(1)
            if (fehler <= 9).mean() >= .55:
                folgen += 1
                break
    return folgen >= 2


def wie_andere(ms, i, a, b, fenster):
    """Je Bild von Folge i zwischen a und b: (gleich wie in anderen Folgen, nur Schwarz oder Tafel, ganz schwarz)"""
    m = ms[i]['bilder'][int(a * FPS):int(b * FPS)]
    v, gut = merkmale(m)
    stimmen, n = np.zeros(len(v), int), 0
    for j in sorted((j for j in fenster if j != i), key=lambda j: abs(j - i))[:7]:
        c, d = fenster[j]
        w, g = merkmale(ms[j]['bilder'][int(c * FPS):int(d * FPS)])
        if not len(w):
            continue
        gleich = ((v @ w.T) > .93) & gut[:, None] & g[None]
        x, y = np.where(gleich)
        if len(x) < 12:
            continue
        zahl = np.convolve(np.bincount(y - x + len(v)), [1, 1, 1], 'same')
        k, t = int(zahl.argmax()) - len(v), np.zeros(len(v), bool)
        for q in (-1, 0, 1):
            u = np.arange(len(v)) + k + q
            ok = (u >= 0) & (u < len(w))
            t[ok] |= gleich[np.arange(len(v))[ok], u[ok]]
        if t.sum() >= 5 * FPS:
            stimmen, n = stimmen + t, n + 1
    tafel, schrift = tafeln(m, False)
    return stimmen >= max(2, .4 * n) if n >= 2 else np.zeros(len(v), bool), tafel, m.reshape(len(m), -1).max(1) < 14, n


def intro_kanten(ms, i, wir, jf, fenster):
    """Anfang und Ende des Intros einzeln: Was zwischen den beiden Zeiten liegt, gehoert dazu, wenn es in anderen Folgen gleich ist
    oder nur Schwarz oder Tafel. Rueckgabe: (von, bis, klar)"""
    a, b = max(0, min(wir[0], jf[0]) - 2), max(wir[1], jf[1]) + 2
    gleich, tafel, schwarz, n = wie_andere(ms, i, a, b, fenster)
    if n < 2:
        return wir[0], wir[1], False
    dazu, klar = gleich | tafel, True
    def platz(t):
        return min(len(dazu), max(0, int((t - a) * FPS)))
    von, bis = wir[0], wir[1]
    if abs(wir[0] - jf[0]) > 3:
        lo, hi = platz(min(wir[0], jf[0])), platz(max(wir[0], jf[0]))
        beginn, luecke = hi, 0
        for x in range(hi - 1, lo - 1, -1):
            luecke = 0 if dazu[x] else luecke + 1
            if luecke > FPS:
                break
            if dazu[x]:
                beginn = x
        von = a + beginn / FPS
        if beginn <= lo + FPS:
            von = min(wir[0], jf[0])
        elif beginn >= hi:
            von = max(wir[0], jf[0])
        if wir[0] < jf[0] and 'davor schon gleiche Bilder' in wir[3]:
            von = wir[0]
        elif jf[0] < wir[0] and von > jf[0] + 1 and hi - lo <= 35 * FPS:
            # Vorspann mit jedes Mal anderen Fotos (Banshee) oder schnellen Schnitten (Cold Case): er beginnt mit dem ersten Stueck,
            # das in anderen Folgen gleich ist
            erstes = next((x for x in range(lo, min(beginn, hi - 1)) if gleich[x:x + 2].all()), None)
            if erstes is not None and dazu[erstes:hi].mean() >= .3:
                von = a + erstes / FPS
            elif gleich[lo:hi].mean() > .1:
                klar = False
    if abs(wir[1] - jf[1]) > 3:
        lo, hi = platz(min(wir[1], jf[1])), platz(max(wir[1], jf[1]))
        ende, luecke, dunkel = lo, 0, 0
        for x in range(lo, hi):
            if dunkel >= FPS and not tafel[x]:
                break  # nach dem Schwarz beginnt die Folge, auch wenn dort Bilder aus dem Rueckblick kommen (Homeland)
            dunkel = dunkel + 1 if schwarz[x] else 0
            luecke = 0 if dazu[x] else luecke + 1
            if luecke > FPS:
                break
            if dazu[x]:
                ende = x + 1
        bis = a + ende / FPS
        if ende >= hi - FPS:
            bis = max(wir[1], jf[1])
        elif ende <= lo:
            bis = min(wir[1], jf[1])
            klar = jf[1] < wir[1] or jf[1] - wir[1] <= 6
        if bis < wir[1] - 1:
            # Kuerzen nur, wenn wir nach dem Schwarz noch in die Folge hineinlaufen. Endet unseres selbst am Schwarz, war der Titel dazwischen
            am_schwarz = schwarz[max(0, hi - 3):hi + 3].any()
            nach_schwarz = dunkel >= FPS and hi - ende >= 3 * FPS
            if am_schwarz or not nach_schwarz:
                klar, bis = klar and bool(am_schwarz), wir[1]
    return von, bis, klar and bis - von >= 5


# ---------------------------------------------------------------- Schrift direkt im Video suchen, nur in Zweifelsfaellen
BREIT, HOCH = 320, 180


def fenster_wert(b, n, f, achse):
    """Kleinster, groesster ... Wert in einem Fenster von n Pixeln"""
    x = b
    for d in range(1, n):
        x = f(x, np.roll(b, -d, achse))
    return np.roll(x, n // 2, achse)


def striche(b):
    """Helle Pixel in duennen Strichen: heller als die dunkelste Stelle ein paar Pixel links und rechts. Lange senkrechte Linien
    (Baumstaemme, Tuerrahmen) sind keine Schrift"""
    grund = fenster_wert(fenster_wert(b, 7, np.minimum, 2), 7, np.maximum, 2)
    s = (b.astype(np.int16) - grund > 45) & (b > 110)
    return s & ~fenster_wert(fenster_wert(s, 15, np.logical_and, 1), 15, np.logical_or, 1)


def ist_schrift(b):
    """Steht auf den Bildern Schrift? In ein paar Zeilen wechseln Hell und Dunkel oft, im Rest des Bildes kaum (Laub und Gitter haben
    ueberall gleich viel). Zwischen Textzeilen ist Luft, eine Skyline oder Backsteinwand ist ein einziger hoher Streifen. Tafeln stehen im
    naechsten Bild noch da, Rollschrift ist nur gewandert"""
    s = striche(b)[:, 6:-6, 8:-8]
    n, h = len(s), s.shape[1]
    wechsel = (s[:, :, 1:] != s[:, :, :-1]).sum(2).astype(np.float32)
    oben = np.sort(wechsel, 1)[:, -8:].mean(1)
    dicht, menge, bleibt = oben - np.median(wechsel, 1), s.sum((1, 2)), np.zeros(n)
    for i in np.where(menge >= 150)[0]:
        if max((b - a for a, b in laeufe(wechsel[i] > .45 * oben[i], 1)), default=0) > 16:
            menge[i] = 0
    for i in np.where((menge >= 150) & (dicht >= 24) & (dicht < 38))[0]:
        for j in (i - 1, i + 1):
            if 0 <= j < n and menge[j] >= 25:
                for v in range(-14, 15):
                    x, y = s[i, max(0, v):h + min(0, v)], s[j, max(0, -v):h + min(0, -v)]
                    bleibt[i] = max(bleibt[i], (x & y).sum() / min(x.sum() or 1e9, y.sum() or 1e9))
    return (menge >= 150) & ((dicht >= 24) & (bleibt >= .55) | (dicht >= 38))


def nachsehen(m, a, b):
    """Zwischen a und b in die Videodatei schauen: je halbe Sekunde (Schrift?, Schwarz?, Szene?). Leer, wenn es nicht geht"""
    a, b = max(0, a), min(b, m['dauer'])
    merk = m.setdefault('nachgesehen', {})
    if (a, b) not in merk:
        try:
            roh = subprocess.run(['nice', '-n', '15', 'ffmpeg', '-v', 'error', '-nostdin', '-ss', '%.2f' % a, '-t', '%.2f' % (b - a), '-i', m['pfad'],
                                  '-an', '-sn', '-vf', 'fps=%d,scale=%d:%d:flags=area,format=gray' % (FPS, BREIT, HOCH), '-f', 'rawvideo', 'pipe:1'],
                                 capture_output=True, timeout=300).stdout if b - a >= 2 else b''
        except (OSError, subprocess.TimeoutExpired):
            roh = b''
        bild = np.frombuffer(roh, np.uint8)
        bild = bild[:len(bild) // (BREIT * HOCH) * BREIT * HOCH].reshape(-1, HOCH, BREIT)
        if len(bild):  # Szene: helle Flaechen, die keine Schriftstriche sind
            merk[a, b] = ist_schrift(bild), bild.reshape(len(bild), -1).max(1) < 40, (bild > 50).mean((1, 2)) - striche(bild).mean((1, 2)) > .03
        else:
            merk[a, b] = (np.zeros(0, bool),) * 3
    return merk[a, b]


def schriftanteil(m, a, b):
    """Anteil der Zeit zwischen a und b, in der Schrift zu sehen ist"""
    schrift = nachsehen(m, a, b)[0]
    return float(schrift.mean()) if len(schrift) else 0


def schriftstrecken(m, a, b, weiter=6):
    """[(Beginn, Ende)] der Strecken mit laufender Schrift. Beginnt sie schon am Rand, wird davor weitergesucht. Kurze Aufschriften und
    Untertitel zaehlen nicht, der Beginn liegt am Schwarz davor"""
    schrift, schwarz, _ = nachsehen(m, a, b)
    a = max(0, a)
    if not len(schrift):
        return []
    for _ in range(weiter):
        if a <= 0 or not schrift[:6 * FPS].any():
            break
        neu = max(0, a - 40)
        x, y, _ = nachsehen(m, neu, a)
        if not len(x):
            break
        soll = int(round((a - neu) * FPS))  # manchmal fehlt ein Bild am Ende oder es ist eins zu viel
        x, y = (np.r_[z, np.zeros(max(0, soll - len(z)), bool)][:soll] for z in (x, y))
        schrift, schwarz, a = np.r_[x, schrift], np.r_[y, schwarz], neu
    out = []
    for von, bis in laeufe(schrift, 10 * FPS):
        bis_ende = a + bis / FPS >= min(b, m['dauer']) - 4
        if schrift[von:bis].sum() < 5 * FPS or schrift[von:bis].mean() < .4 or bis - von < (8 if bis_ende else 14) * FPS:
            continue
        k = von
        while k > 0 and schwarz[k - 1] and von - k < 10 * FPS:
            k -= 1
        out.append((a + k / FPS, a + bis / FPS, a + von / FPS))
    return out


# ---------------------------------------------------------------- letzte Pruefung des Abspanns an den Bildern der Staffel
def schlussmerkmale(m, von, bis):
    """Wie merkmale, aber auch fuer kleine Schrift auf Schwarz, deren Bilder fast nur dunkel sind"""
    v = m['bilder'][max(0, int(von * FPS)):max(0, int(bis * FPS))].reshape(-1, 336).astype(np.float32)
    if not len(v):
        return np.zeros((0, 336), np.float32), np.zeros(0, bool)
    v = v - v.mean(1, keepdims=True)
    gut = v.std(1) > 2.5
    return v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-6), gut


def auch_bei_anderen(ms, i, von, bis, weit=60):
    """Je Bild von Folge i zwischen von und bis: in wie vielen anderen Folgen kommt es am Schluss auch vor?"""
    m = ms[i]
    v, gut = schlussmerkmale(m, von, bis)
    zahl = np.zeros(len(v), int)
    for j in sorted((j for j in range(len(ms)) if j != i), key=lambda j: abs(j - i))[:8]:
        x = ms[j]
        w, g = schlussmerkmale(x, x['dauer'] - (m['dauer'] - von) - weit, x['dauer'])
        if g.any():
            zahl += ((v @ w[g].T).max(1) > .95) & gut
    return zahl


def karten_vor_abspann(ms, i, t, jf=None, weit=25):
    """Direkt vor unserem Beginn schon Titelkarte oder Namen, die in anderen Folgen auch am Schluss kommen, dazwischen hoechstens
    Schwarz (SEAL Team, Riverdale, Hawaii Five-0). Rueckgabe: deren Beginn oder None"""
    a = max(0, t - weit)
    zahl = auch_bei_anderen(ms, i, a, t)
    if jf is not None and 3 <= t - jf <= 15:
        zahl[max(0, int((jf - a) * FPS)):] *= 2  # Jellyfin beginnt auch dort: dann genuegt eine andere Folge
    if not len(zahl) or (zahl >= 2).sum() < 3:
        return None
    bild = ms[i]['bilder']
    tafel = tafeln(bild[int(a * FPS):int(a * FPS) + len(zahl)], False)[0]
    dazu, beginn, luecke = tafel | (zahl >= 2), len(zahl), 0
    for x in range(len(zahl) - 1, -1, -1):
        luecke = 0 if dazu[x] else luecke + 1
        if luecke > FPS:
            break
        if dazu[x]:
            beginn = x
    if beginn == 0 and weit < 160:
        return karten_vor_abspann(ms, i, t, jf, weit * 2.5)  # laeuft noch weiter zurueck (Into the Night)
    if (zahl[beginn:] >= 2).sum() < 3 or beginn == 0:
        return None
    # Eine dunkle Schlussszene kann wie eine Tafel aussehen: erst ab dem Schwarz vor dem ersten gleichen Bild zaehlen
    erstes = beginn + int(np.argmax(zahl[beginn:] >= 2))
    schwarz = bild[int(a * FPS):int(a * FPS) + len(zahl)].reshape(-1, 336).max(1) < 20
    while erstes > beginn and schwarz[erstes - 1]:
        erstes -= 1
    von = (int(a * FPS) + erstes) / FPS
    return von if t - von >= 3 and bildwechsel(bild, int(von * FPS)) else None


def szene_am_beginn(ms, i, a, rest):
    """Unser Beginn liegt noch in einer dunklen Szene (Lost, The Blacklist): erst Sekunden spaeter kommen Tafeln, die dann
    durchlaufen. Rueckgabe: der richtige Beginn oder None. rest: ueblicher Abstand zum Ende in der Staffel oder None"""
    m, k = ms[i], int(a[0] * FPS)
    ende = min(len(m['bilder']), k + 90 * FPS)
    tafel = tafeln(m['bilder'][k:ende], False)[0]
    if len(tafel) < 30 * FPS:
        return None
    erste = next((x for x in range(len(tafel) - 12 * FPS) if tafel[x:x + 12 * FPS].mean() >= .85 and tafel[x]), None)
    if erste is None or erste < 4 * FPS or tafel[:erste].mean() > .35:
        return None
    if (auch_bei_anderen(ms, i, k / FPS, (k + erste) / FPS) >= 2).mean() > .1:
        return None  # Titelkarte oder fester Hintergrund, das gehoert dazu
    teil = m['bilder'][k:k + erste].astype(int)
    if max((np.median(teil[:, h].reshape(erste, -1), 1) < 14).mean() for h in (slice(0, 7), slice(7, 12))) > .5 and (
            np.ptp(teil[:, :7, [0, 1, 22, 23]].reshape(erste, -1), axis=1) <= 6).mean() > .5:
        return None  # oben schon Schrift auf Schwarz, unten nur eine Senderleiste (Billions)
    neu = (k + erste) / FPS
    if erste > 15 * FPS and (rest is None or abs(m['dauer'] - neu - rest) > 12):
        return None
    return neu if bildwechsel(m['bilder'], k + erste) else None


def beginn_nach_musik(ms, i, a, funde):
    """Anderen Folgen beginnt der Abspann laengst vorher, mit derselben Musik ueber Bildern (Dexter: Wiedererwachen). Laeuft sie
    hier genauso, beginnt er auch hier dort. Rueckgabe: Beginn oder None"""
    m, rest = ms[i], ms[i]['dauer'] - a[0]
    lang = [j for j, f in enumerate(funde) if j != i and f and f[2] == SICHER and rest + 25 <= ms[j]['dauer'] - f[0] <= rest + 150]
    if not lang or 'ton' not in m:
        return None
    def ton(x, r0, r1):
        return x['ton'][max(0, int((x['dauer'] - r0) / ITEM)):max(0, int((x['dauer'] - r1) / ITEM))].astype(np.uint32)
    stellen, gleich = [], 0
    for j, x in enumerate(ms):
        if j == i or 'ton' not in x:
            continue
        ziel = max(ms[q]['dauer'] - funde[q][0] for q in lang)
        eigen, fremd = ton(m, ziel - 8, rest), ton(x, ziel - 8 + 15, rest - 15)
        if len(eigen) < 80 or len(fremd) < len(eigen):
            continue
        best = (0, 0)
        for d in range(len(fremd) - len(eigen) + 1):
            f = fremd[d:d + len(eigen)] ^ eigen
            g = float((POP[f & 65535] + POP[f >> 16] <= 9).mean())
            best = max(best, (g, d))
        if best[0] >= .65:
            gleich += 1
            if j in lang:
                stellen.append(ms[j]['dauer'] - funde[j][0] + best[1] * ITEM - 15)
    if not stellen or gleich < 2:
        return None
    t = m['dauer'] - min(stellen)
    # auf den naechsten Schnitt legen
    b = m['bilder'][max(0, int((t - 4) * FPS)):int((t + 4) * FPS)].astype(np.int16)
    if len(b) < 2:
        return None
    return max(0, int((t - 4) * FPS)) / FPS + (int(np.abs(np.diff(b, axis=0)).mean((1, 2)).argmax()) + 1) / FPS


def bis_zum_schluss(m, bis):
    """Nach unserem Ende kommen nur noch Tafeln, Schwarz und kurze Logos (THEM, Tote Maedchen luegen nicht): der Abspann geht bis zum
    Ende der Datei. Eine Szene oder Vorschau danach soll dagegen niemand verpassen"""
    if m['dauer'] - bis < 3:
        return False
    tafel = tafeln(m['bilder'][int(bis * FPS):], False)[0]
    if not len(tafel) or tafel.mean() < .6:
        return False
    laengste = max((b - a for a, b in laeufe(~tafel, 1)), default=0)
    return laengste <= 14 * FPS


def gleicher_letzter_teil(ms, i):
    """Kein Abspann gefunden, aber die letzten Sekunden sind in anderen Folgen Bild fuer Bild gleich: Tafeln, Logos, Senderkennung
    (Oktoberfest 1900). Handlung ist das nie. Rueckgabe: Beginn oder None"""
    m = ms[i]
    a = max(0, m['dauer'] - 120)
    zahl = auch_bei_anderen(ms, i, a, m['dauer'], 20)
    tafel = tafeln(m['bilder'][int(a * FPS):int(a * FPS) + len(zahl)], False)[0]
    strecken = [x for x in laeufe((zahl >= 2) | tafel, 2 * FPS) if x[1] >= len(zahl) - 4 * FPS]
    if not strecken or (zahl[strecken[-1][0]:] >= 2).sum() < 10 * FPS:
        return None
    # Davor oft noch ein, zwei andere Namenstafeln auf dunklem Grund: bis zum Schwarz zurueck, mit dem sie beginnen
    k = int(a * FPS) + strecken[-1][0]
    b = m['bilder'][max(0, k - 20 * FPS):k].reshape(-1, 336).astype(np.int16)
    dunkel = np.percentile(b, 96, axis=1) if len(b) else np.zeros(0)  # ohne das Senderlogo in der Ecke
    schwarz = np.where(dunkel < 16)[0]
    if len(schwarz):
        x = int(schwarz[-1])
        ruhig = b[x:].mean(1).max() < 45 and (len(b) - x < 3 or np.median(np.abs(np.diff(b[x:], axis=0)).mean(1)) < 4)
        while x > 0 and dunkel[x - 1] < 16:
            x -= 1
        if ruhig:
            k -= len(b) - x
    return k / FPS


def tafel_nach_intro(ms, i, funde):
    """Direkt nach dem Titel noch eine Tafel, die in anderen Folgen an derselben Stelle steht (Mayday: "This is a true story").
    Rueckgabe: neues Ende oder None"""
    m, bis = ms[i], funde[i]['Intro'][1]
    v, gut = schlussmerkmale(m, bis, bis + 15)
    if not gut.any():
        return None
    zahl = np.zeros(len(v), int)
    for j in sorted((j for j, f in enumerate(funde) if j != i and 'Intro' in f), key=lambda j: abs(j - i))[:8]:
        ende = funde[j]['Intro'][1]
        w, g = schlussmerkmale(ms[j], ende - 10, ende + 15)
        if g.any():
            zahl += ((v @ w[g].T).max(1) > .95) & gut
    tafel = tafeln(m['bilder'][int(bis * FPS):int(bis * FPS) + len(v)], False)[0]
    erste = next((x for x in range(min(len(v), 2 * FPS + 1)) if tafel[x]), 0)  # der Titel blendet oft noch aus
    ende = next((x for x in range(erste, len(v)) if not tafel[x]), len(v))
    if ende - erste < 3 * FPS or ende == len(v) or (zahl[erste:ende] >= 2).sum() < 2 * FPS:
        return None
    return (int(bis * FPS) + ende) / FPS


def rueckblick_kante(m, r, intro):
    """Ein Rueckblick endet am Schwarz. Liegt das unsere nicht dort: gab es kurz vorher eins und wir enden mitten in einer Einstellung,
    laeuft schon die neue Folge (Scorpion). Kommt erst kurz danach eins, fehlte noch ein Stueck (Chicago Fire). Rueckgabe: Ende"""
    bild, k, weit = m['bilder'], int(r[1] * FPS), 8 * FPS
    if k < 20 * FPS or k + weit >= len(bild) or 'Texttafel' in r[3]:
        return r[1]
    schwarz = bild[k - weit:k + weit].reshape(-1, 336).max(1) < 16
    if schwarz[weit - 3:weit + 3].any():
        return r[1]
    x, y = bild[k - 2].astype(float).ravel(), bild[k + 1].astype(float).ravel()
    schnitt = x.std() < 3 or y.std() < 3 or np.corrcoef(x, y)[0, 1] < .9
    davor, danach = np.where(schwarz[:weit])[0], np.where(schwarz[weit:])[0]
    if len(davor) and not schnitt:
        return (k - weit + int(davor[-1]) + 1) / FPS
    if len(danach) and not len(davor):
        e = int(danach[0])
        while e < weit and schwarz[weit + e]:
            e += 1
        ende = (k + e) / FPS
        if not intro or not r[1] - 3 <= intro[0] < ende + 1:
            return ende
    return r[1]


def abspann_pruefen(ms, funde, jf=None):
    """Zum Schluss jeden Abspann noch einmal an den Bildern pruefen: beginnt er zu spaet, zu frueh oder hoert er zu frueh auf?"""
    if len(ms) < 3:
        return funde
    aus = [f.get('Outro') for f in funde]
    rest, n = haeufung([m['dauer'] - a[0] for m, a in zip(ms, aus) if a and a[2] == SICHER], 5)
    ueblich = rest if n >= 5 and n >= .6 * len(ms) else None
    out = []
    schluss = [gleicher_letzter_teil(ms, i) if not a or a[2] == UNSICHER else None for i, a in enumerate(aus)]
    fest = sum(x is not None for x in schluss) >= 3
    for i, (m, f, a) in enumerate(zip(ms, funde, aus)):
        if fest and schluss[i] is not None:
            f = dict(f)
            f['Outro'] = (schluss[i], m.get('angabe', m['dauer']), SICHER, 'die letzten Bilder sind in jeder Folge gleich')
            out.append(f)
            continue
        if not a or a[2] == UNSICHER or m['dauer'] - a[0] > ENDE:
            out.append(f)
            continue
        von, bis, warum = a[0], a[1], ''
        spaeter = szene_am_beginn(ms, i, a, ueblich) if a[3].startswith(('Schrift auf Schwarz', 'Kapitelmarke')) else None
        if spaeter is not None:
            von, warum = spaeter, ', davor noch eine dunkle Szene'
        else:
            t = karten_vor_abspann(ms, i, von, jf[i]['Outro'][0] if jf and 'Outro' in jf[i] else None)
            if t is not None:
                von, warum = t, ', davor schon Titel oder Namen wie in der Staffel'
            else:
                t = beginn_nach_musik(ms, i, a, aus)
                if t is not None and t < von - 20:
                    von, warum = t, ', die gleiche Musik beginnt schon frueher'
                elif a[3].startswith('kurze Schrift') and ueblich and ueblich - (m['dauer'] - von) > 15:
                    # nur die letzten Tafeln, der Abspann davor laeuft ueber Bildern (Profiling Paris): zum Schnitt, wo er sonst beginnt
                    k = int((m['dauer'] - ueblich - 4) * FPS)
                    d = np.abs(np.diff(m['bilder'][k:k + 8 * FPS].astype(np.int16), axis=0)).mean((1, 2))
                    von, warum = (k + int(d.argmax()) + 1) / FPS, ', Beginn wie in der Staffel'
        if bis_zum_schluss(m, bis):
            bis = m.get('angabe', m['dauer'])
        if warum or bis != a[1]:
            f = dict(f)
            f['Outro'] = (von, bis, SICHER if warum else a[2], a[3] + warum.replace('frueher', 'früher')) + tuple(a[4:])
        out.append(f)
    return out


def schrift_pruefen(ms, funde, jf):
    """Wo der Abspann zweifelhaft ist, in der Videodatei nachsehen, ab wann wirklich Namen laufen, auch ueber Bildern (The Grand Tour,
    Profiling Paris). Zweifelhaft heisst: nicht sicher, nur an der Musik erkannt, weit weg vom Ueblichen der Staffel oder gar nicht da"""
    aus = [f.get('Outro') for f in funde]
    rest, n = haeufung([m['dauer'] - a[0] for m, a in zip(ms, aus) if a and a[2] == SICHER], 6)
    ueblich = rest if n >= 4 and n >= .5 * len(ms) else None
    out = []
    for m, f, a, j in zip(ms, funde, aus, jf):
        d, j = m['dauer'], j.get('Outro')
        ende = m.get('angabe', d)
        out.append(f)
        if 'pfad' not in m or (a and d - a[0] > ENDE) or (not a and ueblich is None):
            continue
        if not a:
            strecken = [x for x in schriftstrecken(m, d - ueblich - 25, d) if abs(d - x[0] - ueblich) <= 12 or (x[1] >= d - 6 and d - x[0] <= ueblich + 60)]
            if strecken:
                out[-1] = dict(f, Outro=(strecken[0][0], ende, SICHER, 'Schrift im Bild bis zum Schluss' if abs(d - strecken[0][0] - ueblich) > 12 else
                                         'Schrift im Bild, gleich weit vor dem Ende wie in der Staffel'))
            continue
        fremd = ueblich is not None and abs(d - a[0] - ueblich) > 8
        if a[2] == SICHER and not fremd and not re.search('^gleiche Musik|^Kapitel heißt|^Zeit von Jellyfin, die Musik|Jellyfin hat eine andere Zeit', a[3]):
            continue
        punkte = [a[0]] + ([j[0]] if j and abs(j[0] - a[0]) <= 200 else []) + ([d - ueblich] if fremd and ueblich <= ENDE else [])
        strecken = schriftstrecken(m, min(punkte) - 20, max(punkte) + 25)
        neu = grund = None
        drin = [x for x in strecken if x[0] - 8 <= a[0] <= x[1] + (15 if x[1] - x[0] >= 30 else 8)]
        if drin:
            x = drin[-1]
            # Aussetzer bei blasser Schrift (Elite): beginnt kurz davor schon eine Strecke genau dort, wo es in der Staffel ueblich ist?
            x = next((y for y in strecken if ueblich is not None and y[0] < x[0] and x[0] - y[1] <= 20 and abs(d - y[0] - ueblich) <= 8 <
                      abs(d - x[0] - ueblich)), x)
            besser = ueblich is not None and abs(d - x[0] - ueblich) < abs(d - a[0] - ueblich) - 3
            einig = a[2] == SICHER and j and abs(j[0] - a[0]) <= 3
            if a[0] - x[2] <= 1.5:
                if a[2] != SICHER:
                    neu, grund = a[0], a[3].split(', Jellyfin hat')[0] + ', dort beginnt die Schrift'
            elif (besser and (a[0] - x[0] > 8 or a[3].startswith('gleiche Musik')) if einig or (fremd and a[2] == SICHER) else
                  a[0] - x[0] <= 12 or besser or ueblich is None or fremd or (j and abs(j[0] - x[0]) <= 4)) and (
                    schriftanteil(m, x[2], a[0]) >= (.6 if einig else .5)):
                neu, grund = x[0], 'Schrift im Bild beginnt schon dort'
        elif fremd or a[2] != SICHER:
            passt = [x for x in strecken if (ueblich is not None and abs(d - x[0] - ueblich) <= 12) or (j and abs(j[0] - x[0]) <= 4)]
            if passt and not (ueblich is not None and not fremd):
                # Laufen dazwischen nur Schwarz und kleine Titel, ist das schon der Abspann (Lupin, Pine Gap). Es muss noch eine Szene kommen
                t, szene = passt[-1][0], nachsehen(m, a[0] + 1, passt[-1][0])[2]
                if t > a[0] and (a[2] != SICHER or (j and abs(j[0] - t) <= 4) or (len(szene) and szene.mean() >= .3)):
                    neu, grund = t, 'Schrift im Bild beginnt erst dort'
        if neu is not None:
            out[-1] = dict(f, Outro=(neu, a[1] if a[1] >= d - 1 or neu <= a[0] else ende, SICHER, grund))
    return out


def klare_faelle(ms, funde, jf):
    """Wacklig heisst nur: Jellyfin sagt etwas anderes. Liegen beide dicht beieinander oder sitzt unsere Zeit in der ganzen Staffel auf die
    Sekunde gleich, ist das kein Zweifel mehr"""
    reste = [m['dauer'] - f['Outro'][0] if 'Outro' in f else None for m, f in zip(ms, funde)]
    for i, (m, f, j) in enumerate(zip(ms, funde, jf)):
        for art in ('Recap', 'Intro', 'Outro'):
            a, b = f.get(art), j.get(art)
            if not a or not b or a[2] != WACKLIG or len(a) > 4:
                continue
            klar = ''
            if art == 'Outro':
                gleich = sum(abs(r - reste[i]) <= 1.5 for k, r in enumerate(reste) if k != i and r is not None and funde[k]['Outro'][2] == SICHER)
                if abs(a[0] - b[0]) <= 4:
                    klar = 'fast wie Jellyfin'
                elif gleich >= 4:
                    klar = 'in der Staffel auf die Sekunde gleich'
                elif a[0] <= b[0] and b[1] < a[1] - 30:
                    klar = 'Jellyfin hat nur ein Stück davon'
            elif art == 'Recap':
                klar = 'fast wie Jellyfin' if abs(a[1] - b[1]) <= 5 else ''
            elif max(abs(a[0] - b[0]), abs(a[1] - b[1])) <= 6 and bildwechsel(m['bilder'], int(round(a[1] * FPS))):
                klar = 'fast wie Jellyfin, endet am Schnitt'
            if klar:
                f[art] = (a[0], a[1], SICHER, a[3].split(', Jellyfin hat')[0] + ', ' + klar)
    return funde


def intro_nach_laenge(wir, jf, laengen):
    """Die Intros einer Staffel sind gleich lang. Weicht nur eine der beiden Zeiten davon ab, stimmt die andere.
    laengen: die sicheren Intros der anderen Folgen. Rueckgabe: 'wir', 'jellyfin' oder None"""
    if len(laengen) < 2:
        return None
    typ = float(np.median(laengen))
    if sum(abs(x - typ) <= 5 for x in laengen) < max(2, .6 * len(laengen)):
        return None
    a, b = abs(wir[1] - wir[0] - typ), abs(jf[1] - jf[0] - typ)
    return 'wir' if a <= 5 and b >= a + 3 else 'jellyfin' if a > 6 and b <= 4 else None


def umschliesst(wir, jf):
    """Jellyfins Intro ist deutlich laenger als unseres, enthaelt es und unseres ist nicht durch gleiche Bilder belegt"""
    belegt = re.search('gleiche Bilder in (?!1\\b)', wir[3]) and jf[1] - jf[0] < wir[1] - wir[0] + 15
    return not belegt and jf[0] <= wir[0] + 2 and jf[1] >= wir[1] - 7 and jf[1] - jf[0] >= wir[1] - wir[0] + 5


def zweite_meinung(ms, funde, jf):
    """Jellyfins eigene Funde als zweite Meinung. jf: je Folge {art: (von, bis)}
    Einig: dann ist die Zeit sicher. Nur Jellyfin: uebernehmen, wenn es zu den sicheren Funden der Staffel passt.
    Uneinig: die Bilder entscheiden. Kam Jellyfins Zeit zum Zug, steht die eigene als fuenfter Wert dabei."""
    def sicher(art):
        return [(m, x[art]) for m, x in zip(ms, funde) if art in x and x[art][2] == SICHER]
    reste = [m['dauer'] - z[0] for m, z in sicher('Outro')]
    intros, rueck = [z for _, z in sicher('Intro')], [z[1] for _, z in sicher('Recap')]
    # Liegt Jellyfin in mehreren Folgen gleich weit daneben (etwa weil es den Abspann ueber Bildern nie mitzaehlt), ist das
    # kein Zweifel an der einzelnen Folge
    weg = {}
    for x, j in zip(funde, jf):
        for art in j:
            if art in x and x[art][2] == SICHER and art != 'Recap':
                d = (j[art][0] - x[art][0], 0 if art == 'Outro' else j[art][1] - x[art][1])
                if max(map(abs, d)) > 3:
                    weg.setdefault(art, []).append(d)
    # Titelkarte mitten in der Folge, jedes Mal vor einem anderen Bild (z. B. Better Call Saul): nur Jellyfin findet sie ueber die
    # Musik. Gleich lang in den meisten Folgen, also stimmt sie
    allein = [j['Intro'][1] - j['Intro'][0] for x, j in zip(funde, jf) if 'Intro' in j and 'Intro' not in x and not x.get('deckt')]
    ueblich, n = haeufung(allein, 3) if allein else (0, 0)
    karte = len(intros) <= .2 * len(ms) and n >= 4 and n >= .6 * len(ms)
    # Abspann ueber Bildern (z. B. Miniatur Wunderland): nur Jellyfin findet ihn ueber die Musik. Liegt er in den meisten Folgen
    # gleich weit vor dem Ende und widerspricht kein eigener sicherer Fund, stimmt er
    schluss, n = haeufung([m['dauer'] - j['Outro'][0] for m, j in zip(ms, jf) if 'Outro' in j], 3)
    immer = n >= 5 and n >= .8 * sum('Outro' in j for j in jf)
    musik = n >= 4 and n >= .6 * len(ms) and schluss <= 180 and all(abs(r - schluss) <= 6 for r in reste)
    # Wir haben nur ein Stueck der Musik und keine gleichen Bilder (Banshee: jedes Mal andere Fotos), Jellyfin in der ganzen Staffel
    # ein gleich langes Intro, das unseres umschliesst: dann stimmt seines
    ganz = [j['Intro'][1] - j['Intro'][0] for j in jf if 'Intro' in j]
    belegt = [z[1] - z[0] for z in intros if 'gleiche Bilder in' in z[3]]
    laenge, n = haeufung(ganz, 4) if ganz else (0, 0)
    laenger = laenge if n >= 4 and n >= .6 * len(ganz) and laenge <= 150 else 0
    fenster = {}
    for i, (x, j) in enumerate(zip(funde, jf)):
        z = [y[:2] for y in (x.get('Intro'), j.get('Intro')) if y and y[1] - y[0] <= 170]
        if z and max(y[1] for y in z) - min(y[0] for y in z) <= 300:
            fenster[i] = max(0, min(y[0] for y in z) - 30), max(y[1] for y in z) + 15
    out = []
    for i, (m, x, j) in enumerate(zip(ms, funde, jf)):
        neu = dict(x)
        for art, (von, bis) in j.items():
            wir = x.get(art)
            # Sind unsere Laengen durch gleiche Bilder belegt und untereinander gleich, bleiben sie (Young Sheldon)
            eigen = wir and 'gleiche Bilder in' in wir[3] and len(belegt) >= 4 and abs(wir[1] - wir[0] - float(np.median(belegt))) <= 4 and laenger - (wir[1] - wir[0]) < 12
            if art == 'Intro' and wir and laenger and not eigen and umschliesst(wir, (von, bis)) and abs(bis - von - laenger) <= 10:
                neu[art] = (von, max(bis, wir[1]) if wir[1] - bis <= 5 else bis, SICHER, 'Zeit von Jellyfin, in der Staffel gleich lang, bei uns nur ein Teil', tuple(wir[:2]))
                if 'Recap' in neu and neu['Recap'][1] > von + 5:
                    del neu['Recap']  # die Bilder des Vorspanns sahen wie ein Rueckblick aus
                continue
            if wir:
                if wir[2] != SICHER and abs(wir[0] - von) <= 3 and (art == 'Outro' or abs(wir[1] - bis) <= 3):
                    # Musik aus nur einer anderen Folge: Jellyfin vergleicht genauso und irrt sich dann genauso
                    stufe = MITTEL if wir[3].startswith('nur in einer anderen Folge') else SICHER
                    neu[art] = (wir[0], wir[1], stufe, wir[3] + ', Jellyfin sagt dasselbe')
                elif abs(wir[0] - von) > 3 or (art != 'Outro' and abs(wir[1] - bis) > 3):
                    # Laeuft zwischen den beiden Zeiten schon Schrift, stimmt die fruehere, egal was in der Staffel ueblich ist
                    if art == 'Outro' and m['dauer'] - min(von, wir[0]) <= 600 and schrift_laeuft(m, min(von, wir[0]), max(von, wir[0])):
                        neu[art] = (wir[0], wir[1], SICHER, wir[3] + ', bei Jellyfin läuft schon Schrift') if wir[0] < von else (
                            von, min(bis, m.get('angabe', m['dauer'])), SICHER, 'Zeit von Jellyfin, bei uns läuft schon Schrift', tuple(wir[:2]))
                        continue
                    if art == 'Outro' and wir[0] < von and wir[2] == SICHER and nur_tafeln(m, wir[0], von):
                        neu[art] = (wir[0], wir[1], SICHER, wir[3] + ', bei Jellyfin fehlt der Anfang')
                        continue
                    if art == 'Outro' and von < wir[0] and wir[0] - von <= 240 and gleicher_schluss(ms, i, von, wir[0]):
                        neu[art] = (von, min(bis, m.get('angabe', m['dauer'])), SICHER, 'Zeit von Jellyfin, die Bilder ab dort sind in der Staffel gleich', tuple(wir[:2]))
                        continue
                    if art == 'Outro' and von < wir[0] and m['dauer'] - von <= 600:
                        warum = ('dort wird es schwarz, danach nur noch Tafeln' if beginnt_schwarz(m, von, wir[0]) else
                                 'nur Tafeln wie in der Staffel' if tafeln_wie_andere(ms, jf, funde, i, von, wir[0]) else
                                 'davor schon der Titel wie in der Staffel' if titel_vor_abspann(ms, i, von, wir[0]) else
                                 'die Musik ab dort ist in der Staffel gleich' if gleiche_schlussmusik(ms, i, von, wir[0]) else
                                 'dort wird es schwarz, in der Staffel immer gleich weit vor dem Ende' if immer and abs(m['dauer'] - von - schluss) <= 4 and
                                 schwarz_bei(m, von) else '')
                        if warum:
                            neu[art] = (von, min(bis, m.get('angabe', m['dauer'])), SICHER, 'Zeit von Jellyfin, ' + warum, tuple(wir[:2]))
                            continue
                    if art == 'Intro' and wir[2] == SICHER:
                        a, b, klar = intro_kanten(ms, i, wir, (von, bis), fenster)
                        if klar:
                            anders = max(abs(a - wir[0]), abs(b - wir[1])) > 1
                            neu[art] = (a, b, SICHER, wir[3] + (', Grenzen mit Jellyfin abgeglichen' if anders else ', Jellyfins Grenzen passen nicht zu den Bildern')) + ((tuple(wir[:2]),) if anders else ())
                            continue
                    d = (von - wir[0], 0 if art == 'Outro' else bis - wir[1])
                    if wir[2] == SICHER and sum(abs(d[0] - a) <= 2 + .12 * abs(d[0]) and abs(d[1] - b) <= 2 for a, b in weg.get(art, [])) >= 5:
                        continue
                    if art == 'Intro' and wir[2] == SICHER:
                        besser = intro_nach_laenge(wir, (von, bis), [z[1] - z[0] for n, z in sicher(art) if n is not m]) if 'gleiche Bilder in' in wir[3] else (
                            # nur an der Musik erkannt, in der ganzen Staffel keine gleichen Bilder: das laengere Stueck umfasst unseres (Peaky Blinders)
                            'jellyfin' if not belegt and von <= wir[0] + 3 and bis >= wir[1] - 1 and bis - von >= wir[1] - wir[0] + 5 else None)
                        if 'Titeltafel mit Schrift' in wir[3]:
                            neu[art] = wir  # Jellyfin nimmt die Musik der naechsten Szene noch mit (Ozark)
                            continue
                        if besser == 'wir':
                            neu[art] = (wir[0], wir[1], SICHER, wir[3] + ', so lang wie in der Staffel')
                            continue
                        if besser:
                            neu[art] = (von, bis, SICHER, 'Zeit von Jellyfin, ' + ('so lang wie in der Staffel' if belegt else 'bei uns nur ein Teil der Musik'), tuple(wir[:2]))
                            continue
                    besser, klar = schiedsrichter(m, art, wir, (von, bis), [(n, z) for n, z in sicher(art) if n is not m])
                    if not klar and wir[2] == UNSICHER:
                        continue  # zwei unsichere Zeiten, die sich widersprechen: keine davon eintragen (Ozark)
                    if not klar and wir[2] == SICHER:
                        besser = 'wir'
                    if besser == 'wir':
                        neu[art] = (wir[0], wir[1], SICHER if klar else WACKLIG, wir[3] + (
                            ', die Bilder passen besser als bei Jellyfin' if klar else ', Jellyfin hat eine andere Zeit'))
                    else:
                        neu[art] = (von, min(bis, m.get('angabe', m['dauer'])), SICHER if klar else WACKLIG,
                                    'Zeit von Jellyfin, ' + ('die Bilder passen besser' if klar else 'unsere Erkennung hat eine andere'), tuple(wir[:2]))
                continue
            if art == 'Outro':
                passt = von < m['dauer'] - 10 and sum(abs(m['dauer'] - von - r) <= 6 for r in reste) >= 3 or (
                    musik and abs(m['dauer'] - von - schluss) <= 3)
            elif art == 'Intro':
                passt = sum(abs((bis - von) - (z[1] - z[0])) <= 3 and abs(von - z[0]) <= 120 for z in intros) >= 3 or (karte and abs(bis - von - ueblich) <= 4)
            else:
                passt = von <= 3 and (x.get('quote') or 0) >= .55 and sum(abs(bis - b) <= 12 for b in rueck) >= 2
            if passt and not any(a in x and min(bis, x[a][1]) - max(von, x[a][0]) > 3 for a in ('Recap', 'Intro', 'Outro')):
                neu[art] = (von, min(bis, m.get('angabe', m['dauer'])), SICHER, 'nur Jellyfin hat es gefunden, passt zur Staffel')
        out.append(neu)
    neu = [tafel_nach_intro(ms, i, out) if 'Intro' in x and x['Intro'][2] == SICHER else None for i, x in enumerate(out)]
    for x, t in zip(out, neu):
        if t is not None and not (x.get('Outro') and t > x['Outro'][0]):
            z = x['Intro']
            x['Intro'] = (z[0], t, SICHER, z[3] + ', danach noch eine Tafel wie in der Staffel') + tuple(z[4:])
    for m, x in zip(ms, out):
        r, t = x.get('Recap'), x.get('Intro')
        if r and EINE_SZENE in r[3]:
            if r[2] == MITTEL and 'Jellyfin' not in r[3]:
                del x['Recap']
                continue
            r = x['Recap'] = r[:3] + (r[3].replace(EINE_SZENE, ''),) + tuple(r[4:])
        if r and t and r[2] != UNSICHER and t[2] == SICHER and t[0] > 20 and 1 <= t[0] - r[1] <= 10:
            x['Recap'] = (r[0], t[0], r[2], r[3] + ', bis zum Intro') + tuple(r[4:])  # dazwischen nur Schwarz oder der Rest davon
            continue
        if r and r[2] != UNSICHER:
            ende = rueckblick_kante(m, r, x.get('Intro'))
            if abs(ende - r[1]) >= 1:
                x['Recap'] = (r[0], ende, r[2], r[3] + ', bis zum Schwarz') + tuple(r[4:])
    return klare_faelle(ms, schrift_pruefen(ms, abspann_pruefen(ms, out, jf), jf), jf)
