"""Startet das Programm und nimmt nach einem misslungenen Update wieder die vorige Version.
Updates liegen unter /config/programm/<Nummer>, die mitgelieferte Version unter /app."""
import os
import signal
import subprocess
import sys
import time
import urllib.request

HIER = os.path.dirname(os.path.abspath(__file__))
PROGRAMM = os.path.join(os.environ.get('ORDNER', '/config'), 'programm')
PORT = os.environ.get('PORT', '8098')
NEU = 42  # Endcode: bitte neu starten, es gibt eine andere Version
lauf = {'p': None, 'ende': False}


def nummer(ordner):
    try:
        with open(os.path.join(ordner, 'VERSION')) as f:
            return int(f.readline())
    except (OSError, ValueError):
        return 0


def schlecht():
    try:
        with open(os.path.join(PROGRAMM, 'schlecht')) as f:
            return {int(x) for x in f.read().split()}
    except (OSError, ValueError):
        return set()


def waehle():
    """Hoechste Version, die nicht schon einmal misslungen ist"""
    alle = [HIER]
    if os.path.isdir(PROGRAMM):
        alle += [os.path.join(PROGRAMM, n) for n in os.listdir(PROGRAMM) if n.isdigit()]
    gut = [o for o in alle if o == HIER or (nummer(o) == int(os.path.basename(o)) and nummer(o) not in schlecht())]
    return max(gut, key=nummer)


def lebt(p, version, sek=45):
    bis = time.time() + sek
    while time.time() < bis and p.poll() is None and not lauf['ende']:
        try:
            with urllib.request.urlopen('http://127.0.0.1:%s/api/lebt' % PORT, timeout=3) as r:
                if r.read().strip() == str(version).encode():
                    return True
        except OSError:
            pass
        time.sleep(.5)
    return False


def beenden(*_):
    lauf['ende'] = True
    if lauf['p']:
        lauf['p'].terminate()


def main():
    signal.signal(signal.SIGTERM, beenden)
    signal.signal(signal.SIGINT, beenden)
    stuerze = []
    while not lauf['ende']:
        ordner = waehle()
        version = nummer(ordner)
        p = lauf['p'] = subprocess.Popen([sys.executable, os.path.join(ordner, 'server.py')])
        gut = lebt(p, version)
        code = p.wait() if gut else None
        if lauf['ende']:
            break
        if code == NEU:
            stuerze = []
            continue
        if not gut and p.poll() is None:
            p.kill()
            p.wait()
        stuerze = [t for t in stuerze if time.time() - t < 600] + [time.time()]
        print('Version %d %s' % (version, 'ist abgebrochen' if gut else 'startet nicht'), flush=True)
        if ordner != HIER and (not gut or len(stuerze) >= 3):
            with open(os.path.join(PROGRAMM, 'schlecht'), 'a') as f:
                f.write('%d\n' % version)
            stuerze = []
            print('Zurück zur vorigen Version', flush=True)
        else:
            time.sleep(5)
    if lauf['p'] and lauf['p'].poll() is None:
        lauf['p'].wait(8)


if __name__ == '__main__':
    main()
