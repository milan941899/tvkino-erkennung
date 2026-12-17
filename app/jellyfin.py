"""Zugriff auf Jellyfin und Intro Skipper. Der Schluessel geht nur an die eingetragene Adresse."""
import json
import urllib.error
import urllib.parse
import urllib.request

from lager import Hinweis

TICKS = 10_000_000
ARTEN = {'Recap': 'Recap', 'Intro': 'Introduction', 'Outro': 'Credits'}  # Jellyfin -> Intro Skipper


class Fehler(Hinweis):
    pass


class KeineWeiterleitung(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Jellyfin:
    def __init__(self, adresse, schluessel):
        self.adresse, self.schluessel = adresse.rstrip('/'), schluessel
        self.oeffner = urllib.request.build_opener(KeineWeiterleitung())

    def ruf(self, art, pfad, daten=None, **frage):
        url = self.adresse + pfad + ('?' + urllib.parse.urlencode(frage) if frage else '')
        req = urllib.request.Request(url, method=art, data=json.dumps(daten).encode() if daten is not None else None, headers={
            'Authorization': 'MediaBrowser Token="%s"' % urllib.parse.quote(self.schluessel, safe=''),
            'Accept': 'application/json', 'Content-Type': 'application/json'})
        try:
            with self.oeffner.open(req, timeout=40) as r:
                text = r.read()
                return json.loads(text) if text else None
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise Fehler('Jellyfin lehnt den API-Schlüssel ab')
            raise Fehler('Jellyfin antwortet mit Fehler %d bei %s' % (e.code, pfad.split('/')[1]))
        except (OSError, ValueError) as e:
            raise Fehler('Jellyfin nicht erreichbar (%s)' % type(e).__name__)

    def version(self):
        return (self.ruf('GET', '/System/Info') or {}).get('Version', '?')

    def skipper(self):
        """Version von Intro Skipper oder ''"""
        try:
            return (self.ruf('GET', '/MediaSegmentsApi') or {}).get('version', '')
        except Fehler:
            return ''

    def folgen(self):
        out, start = [], 0
        while True:
            d = self.ruf('GET', '/Items', Recursive='true', IncludeItemTypes='Episode', Fields='Path', IsMissing='false',
                         SortBy='SortName', StartIndex=start, Limit=500, EnableImages='false')
            teil = d.get('Items') or []
            out += teil
            start += len(teil)
            if not teil or start >= d.get('TotalRecordCount', 0):
                return out

    def marke(self):
        """Aendert sich, sobald eine Folge dazukommt oder wegfaellt"""
        d = self.ruf('GET', '/Items', Recursive='true', IncludeItemTypes='Episode', IsMissing='false', SortBy='DateCreated',
                     SortOrder='Descending', Limit=1, EnableImages='false') or {}
        return '%s|%s' % (d.get('TotalRecordCount'), ''.join(i['Id'] for i in d.get('Items') or []))

    def spielt(self):
        return any(s.get('NowPlayingItem') and not (s.get('PlayState') or {}).get('IsPaused') for s in self.ruf('GET', '/Sessions', ActiveWithinSeconds=300) or [])

    def zeiten(self, item):
        """Aktuelle Zeiten in Jellyfin: {art: [(von, bis, id)]}"""
        out = {}
        for s in (self.ruf('GET', '/MediaSegments/' + item) or {}).get('Items') or []:
            if s.get('Type') in ARTEN:
                out.setdefault(s['Type'], []).append((s['StartTicks'] / TICKS, s['EndTicks'] / TICKS, s['Id']))
        return out

    def von_hand(self, item):
        """Arten, die jemand in Intro Skipper selbst gesetzt hat. None = diese Plugin-Version verraet es nicht."""
        try:
            liste = self.ruf('GET', '/Episode/%s/Segments' % item)
        except Fehler:
            return None
        return {a: [(s['Start'], s['End']) for s in liste or [] if s['Type'] == n and s['Source'] == 'User'] for a, n in ARTEN.items()}

    def setzen(self, item, art, von, bis, dazu=False):
        """Genau eine Zeit dieser Art eintragen; dazu: vorhandene behalten"""
        alt = {a[2] for a in self.zeiten(item).get(art, [])}
        self.ruf('POST', '/MediaSegmentsApi/' + item, {'ItemId': item, 'Type': art, 'StartTicks': round(von * TICKS),
                                                       'EndTicks': round(bis * TICKS)}, providerId='Intro Skipper')
        # Neuere Plugin-Versionen ergaenzen nur; die alten Eintraege erst entfernen, wenn der neue sicher da ist
        jetzt = self.zeiten(item).get(art, [])
        passt = lambda a: abs(a[0] - von) < .05 and abs(a[1] - bis) < .05
        if not any(passt(a) for a in jetzt):
            raise Fehler('Die Zeit ist in Jellyfin nicht angekommen')
        neu = any(passt(a) and a[2] not in alt for a in jetzt)  # gleiche Zeit nicht doppelt stehen lassen
        for a in jetzt:
            if a[2] in alt and (neu or not passt(a)) and not dazu:
                self.entfernen(item, art, a[2])

    def entfernen(self, item, art, nummer):
        self.ruf('DELETE', '/MediaSegmentsApi/' + nummer, itemId=item, type=art)
