#!/bin/bash
# Baut und startet die Erkennung auf dem Unraid. Videos werden nur lesend eingebunden.
set -e
NAME=tvkino-erkennung
JF="${1:-jellyfin}"
HIER="$(cd "$(dirname "$0")" && pwd)"
IP="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)"

docker inspect "$JF" >/dev/null 2>&1 || { echo "Der Container '$JF' wurde nicht gefunden. Vorhanden sind:"; docker ps --format '  {{.Names}}'; echo "Aufruf dann: bash $0 NAME"; exit 1; }

KERNE=$(( $(nproc) > 1 ? $(nproc) - 1 : 1 ))
ORDNER=()
while IFS='|' read -r quelle ziel; do
  case "$ziel" in ''|/config*|/cache*|/transcode*|/tmp*|/dev*|/etc*|/var/run*|/run*) continue;; esac
  [ -d "$quelle" ] || continue
  ORDNER+=(-v "$quelle:$ziel:ro")
  echo "Videos (nur lesen): $quelle -> $ziel"
done < <(docker inspect -f '{{range .Mounts}}{{.Source}}|{{.Destination}}{{println}}{{end}}' "$JF")
[ ${#ORDNER[@]} -gt 0 ] || { echo "Keine Videoordner bei '$JF' gefunden."; exit 1; }

echo "Container wird gebaut, das dauert ein paar Minuten ..."
docker build -t "$NAME" "$HIER"
mkdir -p "$HIER/config" && chmod 700 "$HIER/config"
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" --restart unless-stopped --cpus "$KERNE" --cpu-shares 128 --memory 2g --security-opt no-new-privileges \
  -p 8098:8098 -e JELLYFIN="http://${IP:-localhost}:8096" -v "$HIER/config:/config" "${ORDNER[@]}" \
  --label net.unraid.docker.managed=dockerman --label 'net.unraid.docker.webui=http://[IP]:[PORT:8098]/' "$NAME" >/dev/null
sleep 3
docker ps --filter "name=^$NAME$" --format '{{.Names}}: {{.Status}}'
echo "Fertig. Seite: http://${IP:-localhost}:8098"
