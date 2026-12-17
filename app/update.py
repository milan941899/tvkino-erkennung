"""Sucht auf GitHub nach einer neueren Version und legt sie neben die laufende"""
import io
import os
import re
import shutil
import tarfile
import time
import urllib.request

import lager
from start import PROGRAMM, nummer, schlecht

PROJEKT = os.environ.get('PROJEKT', 'milan941899/tvkino-erkennung')
ROH = os.environ.get('ROH', 'https://raw.githubusercontent.com/%s/main/app/VERSION' % PROJEKT)
PAKET = os.environ.get('PAKET', 'https://codeload.github.com/%s/tar.gz/refs/heads/main' % PROJEKT)
HIER = os.path.dirname(os.path.abspath(__file__))
ERLAUBT = re.compile(r'^[^/]+/app/([a-z]+\.py|seite\.html|VERSION)$')
VERSION = nummer(HIER)
fund = {'zeit': 0, 'version': 0, 'text': '', 'fehler': ''}


def hol(url, grenze):
    req = urllib.request.Request(url, headers={'User-Agent': 'tvkino-erkennung', 'Cache-Control': 'no-cache'})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = r.read(grenze + 1)
    if len(d) > grenze:
        raise ValueError('Datei zu groß')
    return d


def suche(sofort=False):
    if not sofort and time.time() - fund['zeit'] < 6 * 3600:
        return
    fund['zeit'] = time.time()
    try:
        zeilen = hol(ROH, 5000).decode().strip().split('\n')
        fund.update(version=int(zeilen[0]), text=' '.join(zeilen[1:]).strip(), fehler='')
    except (OSError, ValueError) as e:
        fund.update(fehler='GitHub nicht erreichbar (%s)' % type(e).__name__)


def verfuegbar():
    return fund['version'] if fund['version'] > VERSION else 0


def misslungen():
    return max([v for v in schlecht() if v > VERSION], default=0)


def einspielen():
    """Laedt die neue Version, prueft sie und legt sie ab. Rueckgabe: ihre Nummer"""
    try:
        paket = hol(PAKET, 5_000_000)
    except OSError as e:
        raise lager.Hinweis('GitHub nicht erreichbar (%s)' % type(e).__name__)
    neu = os.path.join(PROGRAMM, 'neu')
    shutil.rmtree(neu, ignore_errors=True)
    os.makedirs(neu)
    try:
        with tarfile.open(fileobj=io.BytesIO(paket), mode='r:gz') as t:
            for m in t:
                n = ERLAUBT.match(m.name)
                if n and m.isfile() and m.size < 1_000_000:
                    with open(os.path.join(neu, n[1]), 'wb') as f:
                        f.write(t.extractfile(m).read())
        for n in os.listdir(neu):
            if n.endswith('.py'):
                with open(os.path.join(neu, n), 'rb') as f:
                    compile(f.read(), n, 'exec')
        version = nummer(neu)
        if version <= VERSION or not all(os.path.exists(os.path.join(neu, n)) for n in ('server.py', 'start.py', 'seite.html')):
            raise lager.Hinweis('Es gibt keine neuere Version')
    except (tarfile.TarError, EOFError, SyntaxError, ValueError, OSError) as e:
        shutil.rmtree(neu, ignore_errors=True)
        raise lager.Hinweis('Das Update ist beschädigt (%s), es bleibt alles beim Alten' % type(e).__name__)
    ziel = os.path.join(PROGRAMM, str(version))
    shutil.rmtree(ziel, ignore_errors=True)
    os.replace(neu, ziel)
    # Bei erneutem Versuch die alte Markierung loeschen; nur die laufende und die neue Version behalten
    rest = schlecht() - {version}
    with open(os.path.join(PROGRAMM, 'schlecht'), 'w') as f:
        f.write(''.join('%d\n' % v for v in sorted(rest)))
    for n in os.listdir(PROGRAMM):
        if n.isdigit() and int(n) not in (version, VERSION):
            shutil.rmtree(os.path.join(PROGRAMM, n), ignore_errors=True)
    return version
