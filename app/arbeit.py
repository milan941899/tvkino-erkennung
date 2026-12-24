"""Arbeitet Staffeln ab: auf Knopfdruck sofort, sonst nachts und nur, wenn niemand schaut"""
import json
import os
import signal
import subprocess
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import erkennung
import lager
import protokoll
from jellyfin import Fehler, Jellyfin

# HEVC nutzt nur gut 3 Threads je Folge, darum zwei nebeneinander
GLEICHZEITIG = int(os.environ.get('GLEICHZEITIG', '2' if (os.cpu_count() or 1) >= 4 else '1'))
RUHE, TAKT = 120, int(os.environ.get('TAKT', '300'))
lage = {'text': 'bereit', 'teil': 0, 'von': 0, 'fehler': '', 'pause': False, 'geschaut': 0}
auftraege, wecker = [], threading.Event()
halt = {'an': False}


def jelly():
    adresse, schluessel = lager.wert('adresse', os.environ.get('JELLYFIN', '')), lager.wert('schluessel')
    if not adresse or not schluessel:
        raise Fehler('Bitte zuerst den API-Schlüssel eintragen')
    return Jellyfin(adresse, schluessel)


def abgleich():
    items = jelly().folgen()
    lager.folgen_abgleich(items)
    lager.setze('abgleich', int(time.time()))


def kennung(pfad):
    s = os.stat(pfad)
    return '1|%d|%d' % (s.st_size, int(s.st_mtime))


def offen(f):
    """Muss diese Folge (neu) gemessen werden?"""
    try:
        if f['stand'] != kennung(f['pfad']):
            return True
        return not f['fehler'] and not os.path.exists(lager.datei(f['id']) + '.npz')
    except OSError:
        return False


def folgen(serie, staffel):
    return lager.lies('SELECT * FROM folge WHERE serie=? AND staffel=? ORDER BY nr, id', serie, staffel)


def stoert(j):
    """Schaut gerade jemand, und soll deswegen pausiert werden?"""
    return lager.wert('durch') != '1' and j.spielt()


def wachen(j, ende):
    """Haelt die Messungen an, solange jemand ueber Jellyfin schaut"""
    seit = 0
    while not ende.wait(5 if seit else 15):
        try:
            schaut = stoert(j)
        except Fehler:
            schaut = False
        if schaut and erkennung.laufend:
            erkennung.signal_an_alle(signal.SIGSTOP)  # auch eine Messung, die gerade erst begonnen hat
            if not seit:
                seit = time.time()
                lage['pause'] = True
                protokoll.schreib('Pause, es schaut jemand')
        elif seit:
            seit = weiter(seit)
    if seit:
        weiter(seit)


def weiter(seit):
    erkennung.signal_an_alle(signal.SIGCONT)
    for x in list(erkennung.laufend.values()):
        x['pausiert'] += time.time() - seit
    lage['pause'] = False
    protokoll.schreib('weiter nach %.0f s Pause' % (time.time() - seit))
    return 0


def messuhr(pfad):
    """Nimmt Tempo, Prozessor und Festplatte fuer das Protokoll auf"""
    lesen = protokoll.lesetempo(pfad)
    t, d = time.time(), protokoll.drossel()

    def fertig(x):
        sek = max(.1, time.time() - t - x['pausiert'])
        return '%.0f s für %.0f min (%.0fx) | %s | %.1f Mbit/s | %.1f Kerne genutzt, %.0f s gebremst | Platte %.0f MB/s | Last %s' % (
            sek, x['dauer'] / 60, x['dauer'] / sek, x['video'], os.path.getsize(pfad) * 8e-6 / x['dauer'], x['cpu'] / sek,
            protokoll.drossel() - d, lesen, protokoll.zeile('/proc/loadavg')[:4]) + (', %.0f s Pause' % x['pausiert'] if x['pausiert'] else '')
    return fertig


NAMEN = {'Recap': 'Rückblick', 'Intro': 'Intro', 'Outro': 'Abspann'}
gemeldet = {}


def uhr(s):
    s = round(s, 1)
    h, m, r = int(s // 3600), int(s % 3600 // 60), s % 60
    t = '%04.1f' % r if r % 1 else '%02d' % r
    return '%d:%02d:%s' % (h, m, t) if h else '%d:%s' % (m, t)


def spanne(z):
    return '%s–%s' % (uhr(z[0]), uhr(z[1]))


def funde_melden(name, da, ms, funde):
    """Schreibt die Ergebnisse ins Protokoll: je Folge, was sich geaendert hat, und fuer die Staffel, was aus der Reihe faellt"""
    for f, m, fund in zip(da, ms, funde):
        alt = json.loads((lager.lies('SELECT zeiten FROM bisher WHERE id=?', f['id']) or [{'zeiten': '{}'}])[0]['zeiten'])
        vorher = {z['art']: json.loads(z['vorher'] or '[]') for z in lager.lies('SELECT * FROM zeit WHERE id=? AND ein_von IS NOT NULL', f['id'])}
        teile = []
        for art, titel in NAMEN.items():
            da_war = vorher.get(art, alt.get(art) or [])
            if fund.get(art) or da_war:
                v = fund.get(art)
                teile.append('%s %s [vorher %s]' % (titel, '%s %s (%s)' % (spanne(v), v[2], v[3]) if v else 'nicht gefunden',
                                                    ', '.join(spanne(a) for a in da_war) or 'nichts'))
        text = 'E%02d von %s: %s' % (f['nr'], uhr(m['dauer']), ' | '.join(teile) or 'nichts gefunden')
        if gemeldet.get(f['id']) != text:
            gemeldet[f['id']] = text
            protokoll.schreib('  ' + text)
    teile, auffaellig, ohne_intro = [], False, False
    for art, titel in NAMEN.items():
        # Vergleichswert: Abspann = Abstand zum Ende, sonst die Laenge
        werte = {f['nr']: (m['dauer'] - x[art][0] if art == 'Outro' else x[art][1] - x[art][0]) for f, m, x in zip(da, ms, funde) if art in x}
        if not werte:
            teile.append(titel + ' nirgends')
            auffaellig |= art == 'Outro'
            ohne_intro = art == 'Intro' and len(da) >= 4
            continue
        mitte = sorted(werte.values())[len(werte) // 2]
        weite = 12 if art == 'Outro' else 8
        # liegt das Intro ganz im Rueckblick, deckt der es mit ab
        fehlt = [f['nr'] for f, x in zip(da, funde) if f['nr'] not in werte and not (art == 'Intro' and x.get('deckt'))]
        fremd = ['E%d: %.0f s' % (n, w) for n, w in werte.items() if abs(w - mitte) > weite and sum(abs(w - x) <= weite for x in werte.values()) < 3] if art != 'Recap' else []
        unsicher = [f['nr'] for f, x in zip(da, funde) if art in x and x[art][2] != erkennung.SICHER]
        auffaellig |= bool(unsicher or fremd or (fehlt and art == 'Outro') or (art == 'Intro' and len(da) >= 4 and len(fehlt) > .25 * len(da) and len(werte) > max(2, .15 * len(da))))
        teile.append('%s %d/%d, üblich %.0f s%s%s%s%s' % (
            titel, len(werte), len(da), mitte, ' vor Ende' if art == 'Outro' else '',
            ', fehlt bei ' + ', '.join('E%d' % n for n in fehlt) if fehlt and art != 'Recap' else '',
            ', nicht sicher bei ' + ', '.join('E%d' % n for n in unsicher) if unsicher else '',
            ', fällt auf ' + ', '.join(fremd) if fremd else ''))
    protokoll.schreib('%s, Überblick: %s' % (name, ' | '.join(teile)))
    for f, m in zip(da, ms):
        if m['dauer'] < .93 * m['angabe']:
            auffaellig = True
            teile.append('E%d: Video endet schon bei %s von %s, Datei wohl unvollständig' % (f['nr'], uhr(m['dauer']), uhr(m['angabe'])))
            protokoll.schreib('%s %s' % (name, teile[-1]))
    if da:
        lager.tu('INSERT OR REPLACE INTO ueberblick VALUES(?,?,?,?)', da[0]['serie'], da[0]['staffel'], ' | '.join(teile), 1 if auffaellig else 2 if ohne_intro else 0)


def vergleich_merken(name, da, ms, eigene, jf, alle):
    """Eine Zeile je Staffel: wo liegen Jellyfin und die eigene Erkennung auseinander?"""
    if not da:
        return
    teile, anders = [], False
    for art, titel in NAMEN.items():
        gleich, gruppen = 0, {}
        for f, m, x, y in zip(da, ms, eigene, jf):
            a, b = x.get(art), y.get(art)
            if a and b:
                beginn, ende = b[0] - a[0], 0 if art == 'Outro' else b[1] - a[1]
                if max(abs(beginn), abs(ende)) <= 3:
                    gleich += 1
                    continue
                wort, zahl = ('Jellyfin früher', -beginn) if beginn < -3 else ('Jellyfin später', beginn) if beginn > 3 else ('Ende anders', ende)
                gruppen.setdefault(wort, []).append('E%d %.0f s%s' % (f['nr'], zahl, '' if a[2] == erkennung.SICHER else ' (wir ' + a[2] + ')'))
            elif a or b:
                gruppen.setdefault('nur wir' if a else 'nur Jellyfin', []).append('E%d' % f['nr'] + ('' if a else ' ' + spanne(b)))
        if gleich or gruppen:
            # Rueckblick und Intro hat Jellyfin oft gar nicht; das allein ist kein Widerspruch
            anders |= any(k != 'nur wir' for k in gruppen) or (art == 'Outro' and bool(gruppen))
            teile.append(titel + ': ' + ', '.join(['%d gleich' % gleich] + ['%s bei %d (%s%s)' % (k, len(v), ', '.join(v[:10]), ' …' if len(v) > 10 else '')
                                                                       for k, v in gruppen.items()]))
    wahl = {'Bilder für uns': 'besser als bei Jellyfin', 'Bilder für Jellyfin': 'die Bilder passen besser', 'unklar': None}
    for wort, grund in wahl.items():
        n = ['%s E%d' % (NAMEN[a], f['nr']) for f, x in zip(da, alle) for a in NAMEN if a in x and (
            x[a][3].endswith(grund) if grund else x[a][2] == erkennung.WACKLIG)]
        if n:
            teile.append('%s: %d (%s%s)' % (wort, len(n), ', '.join(n[:12]), ' …' if len(n) > 12 else ''))
    text = ' | '.join(teile)
    lager.tu('INSERT OR REPLACE INTO vergleich VALUES(?,?,?,?)', da[0]['serie'], da[0]['staffel'], text, int(anders))
    if text:
        protokoll.schreib('%s, Vergleich mit Jellyfin: %s' % (name, text))


def pruefe(serie, staffel, selbst=False):
    """Misst, was fehlt, und vergleicht die Staffel. Von selbst gestartet: danach sichere Zeiten eintragen.
    Rueckgabe: ganz durchgelaufen?"""
    j, ende = jelly(), threading.Event()
    if selbst:
        threading.Thread(target=wachen, args=(j, ende), daemon=True).start()
    try:
        return pruefe_staffel(j, serie, staffel, selbst)
    finally:
        ende.set()


def messe(j, f, selbst, stand):
    """Eine Folge messen. Rueckgabe: False, wenn abgebrochen werden soll"""
    while selbst and not halt['an'] and darf() and stoert(j):
        stand['wartet'] = 'wartet, weil gerade jemand schaut'
        halt_warten(10)
    stand['wartet'] = ''
    if halt['an'] or (selbst and not darf()):
        return False
    if f['neu']:  # vielleicht wird die Datei gerade noch kopiert
        while not halt['an']:
            s = os.stat(f['pfad'])
            rest = RUHE - (time.time() - max(s.st_mtime, s.st_ctime))
            if not 0 < rest <= RUHE:
                break
            stand['wartet'] = 'wartet, bis Folge %d fertig kopiert ist' % f['nr']
            halt_warten(min(rest, 10))
        stand['wartet'] = ''
    if halt['an']:
        return False
    kenn, wer = kennung(f['pfad']), '%s S%02dE%02d' % (f['sname'], f['staffel'], f['nr'])
    stand['laeuft'].append(f['nr'])
    try:
        fertig = messuhr(f['pfad'])
        info = erkennung.messen(f['pfad'], lager.datei(f['id']), lambda: halt['an'])
        lager.tu("UPDATE folge SET stand=?, fehler='' WHERE id=?", kenn, f['id'])
        stand['frisch'].add(f['id'])
        protokoll.schreib(wer + ': ' + fertig(info))
    except erkennung.Abbruch:
        protokoll.schreib(wer + ': angehalten')
        return False
    except Exception as e:  # eine kaputte Datei darf die Staffel nicht aufhalten
        protokoll.schreib('%s: FEHLER %s %s' % (wer, type(e).__name__, str(e)[:300]))
        lager.tu('UPDATE folge SET fehler=?, stand=? WHERE id=?', str(e)[:200], kenn, f['id'])
    finally:
        stand['laeuft'].remove(f['nr'])
    return True


def vorige(serie, staffel):
    """Die letzten gemessenen Folgen der vorigen Staffel mit ihren sicheren Zeiten"""
    r = lager.lies('SELECT MAX(staffel) s FROM folge WHERE serie=? AND staffel<? AND dauer>0', serie, staffel)[0]['s']
    out = []
    for f in folgen(serie, r)[-10:] if r else []:
        if os.path.exists(lager.datei(f['id']) + '.npz'):
            z = {x['art']: (x['von'], x['bis']) for x in lager.lies(
                "SELECT * FROM zeit WHERE id=? AND urteil NOT IN ('falsch','keins') AND (sicher='sicher' OR urteil='passt')", f['id'])}
            out.append((erkennung.laden(lager.datei(f['id'])), z))
    return out


def kapitel(f):
    """Namen der Kapitel, einmal je Datei gelesen"""
    alt = lager.lies('SELECT * FROM kapitel WHERE id=?', f['id'])
    if alt and alt[0]['stand'] == f['stand']:
        return json.loads(alt[0]['namen'])
    try:
        namen = erkennung.kapitelnamen(f['pfad'])
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return []  # beim naechsten Vergleich noch einmal
    lager.tu('INSERT OR REPLACE INTO kapitel VALUES(?,?,?)', f['id'], f['stand'], json.dumps(namen))
    return namen


def pruefe_staffel(j, serie, staffel, selbst):
    liste = folgen(serie, staffel)
    if not liste:
        return True
    name, stand = '%s, Staffel %d' % (liste[0]['sname'], staffel), {'laeuft': [], 'wartet': '', 'frisch': set()}
    zu_messen = []
    for f in liste:
        if not os.path.exists(f['pfad']):
            lager.tu("UPDATE folge SET fehler='Datei im Container nicht zu sehen' WHERE id=?", f['id'])
        elif offen(f):
            zu_messen.append(f)
    with ThreadPoolExecutor(GLEICHZEITIG) as arbeiter:
        auftrag = [arbeiter.submit(messe, j, f, selbst, stand) for f in zu_messen]
        while not all(a.done() for a in auftrag):
            nrn = sorted(stand['laeuft'])
            lage.update(teil=len(liste) - len(zu_messen) + sum(a.done() for a in auftrag), von=len(liste),
                        text='%s: %s' % (name, stand['wartet'] or ('Folge %s wird gemessen' % nrn[0] if len(nrn) == 1 else
                                                                  'Folgen %s werden gemessen' % ' und '.join(map(str, nrn)))))
            time.sleep(.5)
        if not all(a.result() for a in auftrag):
            return False
    frisch = stand['frisch']
    lage.update(text=name + ': Folgen werden verglichen', teil=len(liste), von=len(liste))
    # doppelte Dateien derselben Folge wuerden sich gegenseitig als Rueckblick erkennen
    da, nummern = [], set()
    for f in folgen(serie, staffel):
        if f['nr'] not in nummern and os.path.exists(lager.datei(f['id']) + '.npz'):
            nummern.add(f['nr'])
            da.append(f)
    beginn = time.time()
    ms = [erkennung.laden(lager.datei(f['id'])) for f in da]
    for f, m in zip(da, ms):
        m['namen'] = kapitel(f)
        m['pfad'] = f['pfad']  # in Zweifelsfaellen sucht die Erkennung dort nach der Schrift des Abspanns
    alle = erkennung.staffel(ms, vorige(serie, staffel)) if ms else []
    jf = []
    for f in da:
        jetzt = j.zeiten(f['id'])
        lager.bisher(f['id'], jetzt)
        jf.append(von_jellyfin(f['id'], jetzt, {z['art']: z for z in lager.lies('SELECT * FROM zeit WHERE id=?', f['id'])}))
    eigene, alle = alle, erkennung.zweite_meinung(ms, alle, jf)
    for f, m, funde in zip(da, ms, alle):
        lager.zeiten_merken(f['id'], funde)
        lager.tu('UPDATE folge SET dauer=? WHERE id=?', m['angabe'], f['id'])
    protokoll.schreib('%s: %d Folgen verglichen in %.0f s' % (name, len(da), time.time() - beginn))
    funde_melden(name, da, ms, alle)
    vergleich_merken(name, da, ms, eigene, jf, alle)
    gut = 0
    if selbst or lager.wert('sofort') == '1':
        lage['text'] = name + ': sichere Zeiten werden eingetragen'
        bekannt = {f['nr'] for f in da}
        for f, fund in zip(da, alle):
            ueberholt(j, f, name, fund)
            for z in lager.lies("SELECT * FROM zeit WHERE id=? AND urteil NOT IN ('falsch','keins') AND (sicher IN ('sicher','wacklig') OR urteil='passt')", f['id']):
                if z['ein_von'] is not None:
                    if abs(z['von'] - z['ein_von']) < 1 and abs(z['bis'] - z['ein_bis']) < 1 and f['id'] not in frisch:
                        continue
                    if f['id'] not in frisch and not j.zeiten(z['id']).get(z['art']):
                        continue  # in Jellyfin geloescht, das soll so bleiben
                gut += eintragen(j, z, vorsichtig=True) is True
            aufraeumen(j, f, name, fund['quote'] if f['nr'] - 1 in bekannt else None, f['nr'] == 1 and staffel == 1)
        protokoll.schreib('%s: %d Zeiten eingetragen' % (name, gut))
    lager.tu('UPDATE folge SET neu=0 WHERE serie=? AND staffel=?', serie, staffel)
    return True


def eintragen(j, z, vorsichtig=False, zwang=False):
    """Eine Zeit in Jellyfin eintragen. Von Hand gesetzte Zeiten bleiben unangetastet. Verraet das Plugin nicht, wer eine
    vorhandene Zeit gesetzt hat, bleibt sie bei vorsichtig stehen. Rueckgabe: True, False oder 'fraglich'"""
    alt = j.zeiten(z['id']).get(z['art'], [])
    unser = z['ein_von'] is not None and len(alt) == 1 and abs(alt[0][0] - z['ein_von']) < .1 and abs(alt[0][1] - z['ein_bis']) < .1
    if unser and abs(z['von'] - z['ein_von']) < .1 and abs(z['bis'] - z['ein_bis']) < .1:
        return False
    if alt and not unser and not zwang:
        hand = j.von_hand(z['id'])
        if hand is None and vorsichtig:
            return 'fraglich'
        if hand and hand.get(z['art']):
            return False
    j.setzen(z['id'], z['art'], z['von'], z['bis'])
    lager.tu('UPDATE zeit SET ein_von=?, ein_bis=?, vorher=COALESCE(vorher,?) WHERE id=? AND art=?', z['von'], z['bis'],
             json.dumps([a[:2] for a in alt]), z['id'], z['art'])
    lager.bisher(z['id'], j.zeiten(z['id']))
    return True


def staffel_eintragen(serie, staffel, ersetzen=False):
    j, gut, gelassen, fraglich = jelly(), 0, 0, 0
    if not j.skipper():
        raise Fehler('Das Plugin Intro Skipper antwortet nicht')
    for z in lager.lies('''SELECT z.* FROM zeit z JOIN folge f ON f.id=z.id WHERE f.serie=? AND f.staffel=? AND z.urteil NOT IN ('falsch','keins')
                           AND (z.sicher!='unsicher' OR z.urteil='passt')''', serie, staffel):
        r = eintragen(j, z, vorsichtig=not ersetzen)
        if r == 'fraglich':
            fraglich += 1
        elif r:
            gut += 1
        else:
            gelassen += 1
    return gut, gelassen, fraglich


def ueberholt(j, f, name, fund):
    """Frueher Eingetragenes herausnehmen, das die verbesserte Erkennung nicht mehr findet"""
    for z in lager.lies("SELECT * FROM zeit WHERE id=? AND ein_von IS NOT NULL AND urteil!='passt'", f['id']):
        if z['art'] in fund and fund[z['art']][2] != 'unsicher':
            continue
        for a in j.zeiten(f['id']).get(z['art'], []):
            if abs(a[0] - z['ein_von']) < .1 and abs(a[1] - z['ein_bis']) < .1:
                j.entfernen(f['id'], z['art'], a[2])
                protokoll.schreib('%s E%02d: %s %s wieder herausgenommen' % (name, f['nr'], NAMEN[z['art']], spanne(a)))
        if json.loads(z['vorher'] or '[]'):
            lager.tu('INSERT OR REPLACE INTO entfernt VALUES(?,?,?)', f['id'], z['art'], z['vorher'])
        if z['art'] in fund:
            lager.tu('UPDATE zeit SET ein_von=NULL, ein_bis=NULL, vorher=NULL WHERE id=? AND art=?', f['id'], z['art'])
        else:
            lager.tu('DELETE FROM zeit WHERE id=? AND art=?', f['id'], z['art'])
        lager.bisher(f['id'], j.zeiten(f['id']))


def aufraeumen(j, f, name, quote, erste):
    """Automatischen Rueckblick aus Jellyfin nehmen, den es nicht geben kann: mitten darin liegt das sicher erkannte Intro,
    es ist die allererste Folge, oder fast kein Bild davon kam in den Folgen davor vor"""
    z = {x['art']: x for x in lager.lies('SELECT * FROM zeit WHERE id=?', f['id'])}
    intro = z.get('Intro')
    if 'Recap' in z:
        return
    gut = intro and intro['sicher'] == 'sicher' and intro['urteil'] not in ('falsch', 'keins')
    neu = erste or (quote is not None and quote < .08)
    falsch = [a for a in j.zeiten(f['id']).get('Recap', []) if neu or (gut and a[0] < intro['von'] and a[1] > intro['bis'])]
    hand = j.von_hand(f['id']) if falsch else None
    if not falsch or hand is None or hand.get('Recap'):
        return
    lager.tu('INSERT OR REPLACE INTO entfernt VALUES(?,?,?)', f['id'], 'Recap', json.dumps([a[:2] for a in falsch]))
    for a in falsch:
        j.entfernen(f['id'], 'Recap', a[2])
    lager.bisher(f['id'], j.zeiten(f['id']))
    protokoll.schreib('%s E%02d: falscher Rückblick %s aus Jellyfin entfernt, %s' % (
        name, f['nr'], spanne(falsch[0]), 'erste Folge der Serie' if erste else 'die Bilder sind neu' if neu else 'das Intro liegt mittendrin'))


def zuruecknehmen(serie, staffel):
    for x in lager.lies('SELECT e.* FROM entfernt e JOIN folge f ON f.id=e.id WHERE f.serie=? AND f.staffel=?', serie, staffel):
        j = jelly()
        for k, (von, bis) in enumerate(json.loads(x['zeiten'])):
            j.setzen(x['id'], x['art'], von, bis, dazu=k > 0)
        lager.tu('DELETE FROM entfernt WHERE id=? AND art=?', x['id'], x['art'])
        lager.bisher(x['id'], j.zeiten(x['id']))
    return zurueck(lager.lies('SELECT z.* FROM zeit z JOIN folge f ON f.id=z.id WHERE f.serie=? AND f.staffel=? AND z.ein_von IS NOT NULL',
                              serie, staffel))


def zurueck(liste):
    j, n = jelly(), 0
    for z in liste:
        for a in j.zeiten(z['id']).get(z['art'], []):
            if abs(a[0] - z['ein_von']) < .1 and abs(a[1] - z['ein_bis']) < .1:
                alt = json.loads(z['vorher'] or '[]')
                if not alt:
                    j.entfernen(z['id'], z['art'], a[2])
                for k, (von, bis) in enumerate(alt):
                    j.setzen(z['id'], z['art'], von, bis, dazu=k > 0)
                n += 1
        lager.tu('UPDATE zeit SET ein_von=NULL, ein_bis=NULL, vorher=NULL WHERE id=? AND art=?', z['id'], z['art'])
        lager.bisher(z['id'], j.zeiten(z['id']))
    return n


def urteil(nummer, art, wie, gleich):
    """Passt oder falsch merken. Falsch nimmt Eingetragenes zurueck, passt traegt auf Wunsch gleich ein."""
    z = lager.lies('SELECT * FROM zeit WHERE id=? AND art=?', nummer, art)
    if not z:
        return ''
    lager.tu('UPDATE zeit SET urteil=? WHERE id=? AND art=?', wie, nummer, art)
    melde_urteil(nummer, art, {'passt': 'PASST', 'falsch': 'FALSCH', 'keins': 'GIBT ES NICHT'}.get(wie, 'Urteil zurückgenommen'), z[0])
    if wie == 'keins':
        j = jelly()
        alt = j.zeiten(nummer).get(art, [])
        vorher = json.loads(z[0]['vorher'] or '[]') if z[0]['ein_von'] is not None else [a[:2] for a in alt]
        if vorher:
            lager.tu('INSERT OR REPLACE INTO entfernt VALUES(?,?,?)', nummer, art, json.dumps(vorher))
        for a in alt:
            j.entfernen(nummer, art, a[2])
        lager.tu('UPDATE zeit SET ein_von=NULL, ein_bis=NULL, vorher=NULL WHERE id=? AND art=?', nummer, art)
        lager.bisher(nummer, j.zeiten(nummer))
        return 'Gemerkt: kein %s in dieser Folge' % NAMEN[art]
    if wie == 'falsch' and z[0]['ein_von'] is not None:
        zurueck(z)
        return 'Aus Jellyfin zurückgenommen'
    if wie == 'passt' and gleich:
        return 'Eingetragen' if eintragen(jelly(), z[0], vorsichtig=True) is True else 'Unverändert gelassen: In Jellyfin steht schon eine von Hand gesetzte Zeit'
    return ''


def melde_urteil(nummer, art, wie, z, dazu=''):
    f = lager.lies('SELECT * FROM folge WHERE id=?', nummer)[0]
    protokoll.schreib('%s: %s S%02dE%02d %s%s%s' % (wie, f['sname'], f['staffel'], f['nr'], NAMEN[art],
                                                  ' gefunden %s %s (%s)' % (spanne((z['von'], z['bis'])), z['sicher'], z['grund']) if z else ' nicht gefunden', dazu))


def von_jellyfin(nummer, bisher, zeiten):
    """Was Jellyfin selbst erkannt hat: {art: [von, bis]}. Steht dort inzwischen unsere Zeit, gilt die davor gemerkte."""
    weg = {x['art']: json.loads(x['zeiten']) for x in lager.lies('SELECT * FROM entfernt WHERE id=?', nummer)}
    out = {}
    for art in NAMEN:
        z, da = zeiten.get(art), bisher.get(art) or []
        if z and z['ein_von'] is not None:
            da = [a for a in da if abs(a[0] - z['ein_von']) >= .1 or abs(a[1] - z['ein_bis']) >= .1] or json.loads(z['vorher'] or '[]')
        da = da or weg.get(art) or []
        if da:
            out[art] = max(da, key=lambda a: a[1] - a[0])[:2]
    return out


def berichtigen(nummer, art, von, bis, jellyfin=False):
    """Vom Nutzer eingegebene oder von Jellyfin erkannte Zeit uebernehmen und gleich eintragen"""
    f = lager.lies('SELECT * FROM folge WHERE id=?', nummer)
    if not f or art not in NAMEN:
        raise Fehler('Diese Folge gibt es nicht')
    if jellyfin and f[0]['dauer']:
        bis = min(bis, f[0]['dauer'])  # manche Eintraege reichen knapp ueber das Ende hinaus
    if not 0 <= von < bis or bis - von < 1 or (f[0]['dauer'] and bis > f[0]['dauer'] + 2):
        raise Fehler('Die Zeiten passen nicht zur Folge')
    j = jelly()
    alt = lager.lies('SELECT * FROM zeit WHERE id=? AND art=?', nummer, art)
    melde_urteil(nummer, art, 'VON JELLYFIN' if jellyfin else 'BERICHTIGT', alt[0] if alt else None, ', richtig ist %s' % spanne((von, bis)))
    grund = 'von Jellyfin übernommen' if jellyfin else 'von dir eingegeben'
    if alt:
        lager.tu("UPDATE zeit SET von=?, bis=?, sicher='sicher', grund=?, urteil='passt', wir=NULL WHERE id=? AND art=?", von, bis, grund, nummer, art)
    else:
        lager.tu("INSERT INTO zeit(id,art,von,bis,sicher,grund,urteil) VALUES(?,?,?,?,'sicher',?,'passt')", nummer, art, von, bis, grund)
    eintragen(j, lager.lies('SELECT * FROM zeit WHERE id=? AND art=?', nummer, art)[0], zwang=True)
    for x in lager.lies('SELECT * FROM entfernt WHERE id=? AND art=?', nummer, art):  # frueher herausgenommen: fuer 'Zuruecknehmen' merken
        lager.tu("UPDATE zeit SET vorher=? WHERE id=? AND art=? AND COALESCE(vorher,'[]')='[]'", x['zeiten'], nummer, art)
        lager.tu('DELETE FROM entfernt WHERE id=? AND art=?', nummer, art)
    return '%s %s eingetragen' % (NAMEN[art], spanne((von, bis)))


def darf():
    """Darf jetzt von selbst gerechnet werden?"""
    if lager.wert('pause') == '1':
        return False
    if lager.wert('nachts') != '1':
        return True
    std, von, bis = time.localtime().tm_hour, int(lager.wert('ab', '1')), int(lager.wert('bisuhr', '7'))
    return von <= std < bis if von < bis else std >= von or std < bis


def halt_warten(sek):
    bis = time.time() + sek
    while time.time() < bis and not halt['an']:
        time.sleep(.5)


def liste_alle():
    return json.loads(lager.wert('alle', '[]'))


def alle_starten():
    abgleich()
    lager.setze('alle', json.dumps([[r['serie'], r['staffel']] for r in lager.lies(
        'SELECT serie, staffel FROM folge GROUP BY serie, staffel ORDER BY sname COLLATE NOCASE, staffel')]))
    lager.setze('pause', '0')
    wecker.set()


def regeln_pruefen():
    """Nach einem Update der Erkennung alle schon gemessenen Staffeln neu vergleichen, ohne neu zu messen"""
    if lager.wert('regeln', '1') == str(erkennung.REGELN):
        return
    if lager.wert('sofort') == '1' or liste_alle() or lager.lies('SELECT 1 FROM zeit WHERE ein_von IS NOT NULL LIMIT 1'):
        rest = liste_alle()
        fertig = [[r['serie'], r['staffel']] for r in lager.lies(
            'SELECT serie, staffel FROM folge GROUP BY serie, staffel HAVING SUM(dauer>0) > 0 ORDER BY sname COLLATE NOCASE, staffel')]
        lager.setze('alle', json.dumps(fertig + [x for x in rest if x not in fertig]))
        protokoll.schreib('Erkennung verbessert: %d Staffeln werden neu verglichen' % len(fertig))
    lager.setze('regeln', erkennung.REGELN)


def neuigkeiten():
    """Hoechstens alle 5 Minuten: gibt es in Jellyfin neue Folgen?"""
    if lager.wert('sofort') != '1' or time.time() - lage['geschaut'] < TAKT:
        return
    lage.update(geschaut=time.time(), text='fragt Jellyfin nach neuen Folgen')
    marke = jelly().marke()
    if marke != lager.wert('marke') or time.time() - int(lager.wert('abgleich', '0')) > 21600:
        abgleich()
        lager.setze('marke', marke)


def naechste():
    """Neue Folgen zuerst, dann der Rest von 'Alle Serien'"""
    if lager.wert('sofort') == '1':
        r = lager.lies('SELECT serie, staffel FROM folge WHERE neu=1 ORDER BY sname, staffel LIMIT 1')
        if r:
            return r[0]['serie'], r[0]['staffel']
    r = liste_alle()
    return tuple(r[0]) if r else None


def schleife():
    regeln_pruefen()
    while True:
        wecker.wait(3)
        wecker.clear()
        try:
            while auftraege:
                halt['an'] = False
                lage['fehler'] = ''
                pruefe(*auftraege[0])
                if auftraege:
                    auftraege.pop(0)
            halt['an'] = False
            while not auftraege and darf():
                neuigkeiten()
                s = naechste()
                if not s:
                    break
                lage['fehler'] = ''
                if not pruefe(*s, selbst=True):
                    break
                lager.setze('alle', json.dumps([x for x in liste_alle() if tuple(x) != s]))
        except Exception as e:
            if not isinstance(e, Fehler):
                traceback.print_exc()
                protokoll.schreib(' / '.join(z.strip() for z in traceback.format_exc().split('\n')[-5:]))
            else:
                protokoll.schreib('Jellyfin: %s' % e)
            lage['fehler'] = str(e) if isinstance(e, Fehler) else 'Unerwarteter Fehler: ' + type(e).__name__
            if auftraege:
                auftraege.pop(0)
            else:  # Jellyfin startet vielleicht gerade neu
                lage.update(text='versucht es gleich noch einmal', teil=0, von=0)
                wecker.wait(120)
        lage.update(text='bereit', teil=0, von=0)


def stopp():
    auftraege.clear()
    halt['an'] = True
    if liste_alle() or lager.wert('sofort') == '1':
        lager.setze('pause', '1')
    messung_beenden()


def messung_beenden():
    erkennung.signal_an_alle(signal.SIGTERM)
    erkennung.signal_an_alle(signal.SIGCONT)
