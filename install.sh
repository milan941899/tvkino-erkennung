#!/bin/bash
# Richtet die Erkennung auf dem Unraid ein. Videos werden nur lesend eingebunden.
# Legt auch die Unraid-Vorlage an, damit Updates im Docker-Tab funktionieren.
set -e
NAME=tvkino-erkennung
BILD=ghcr.io/milan941899/tvkino-erkennung:latest
JF="${1:-jellyfin}"
HIER="$(cd "$(dirname "$0")" && pwd)"
VORLAGEN="${VORLAGEN:-/boot/config/plugins/dockerMan/templates-user}"
IP="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)"
ADRESSE="http://${IP:-localhost}:8096"
xml() { printf '%s' "$1" | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g; s/"/\&quot;/g'; }

docker inspect "$JF" >/dev/null 2>&1 || { echo "Der Container '$JF' wurde nicht gefunden. Vorhanden sind:"; docker ps --format '  {{.Names}}'; echo "Aufruf dann: bash $0 NAME"; exit 1; }

KERNE=$(( $(nproc) > 1 ? $(nproc) - 1 : 1 ))
EXTRA=(--restart unless-stopped "--cpus=$KERNE" --cpu-shares=128 --memory=2g --security-opt=no-new-privileges)
ORDNER=()
PFADE=""
while IFS='|' read -r quelle ziel; do
  case "$ziel" in ''|/config*|/cache*|/transcode*|/tmp*|/dev*|/etc*|/var/run*|/run*) continue;; esac
  [ -d "$quelle" ] || continue
  ORDNER+=(-v "$quelle:$ziel:ro")
  PFADE+="  <Config Name=\"Videos $(xml "$ziel")\" Target=\"$(xml "$ziel")\" Default=\"\" Mode=\"ro\" Description=\"gleicher Ordner wie bei Jellyfin, nur lesen\" Type=\"Path\" Display=\"always\" Required=\"true\" Mask=\"false\">$(xml "$quelle")</Config>"$'\n'
  echo "Videos (nur lesen): $quelle -> $ziel"
done < <(docker inspect -f '{{range .Mounts}}{{.Source}}|{{.Destination}}{{println}}{{end}}' "$JF")
[ ${#ORDNER[@]} -gt 0 ] || { echo "Keine Videoordner bei '$JF' gefunden."; exit 1; }

echo "Image wird geladen ..."
docker pull "$BILD"
mkdir -p "$HIER/config" && chmod 700 "$HIER/config"

if [ -d "$(dirname "$VORLAGEN")" ]; then
  mkdir -p "$VORLAGEN"
  cat > "$VORLAGEN/my-$NAME.xml" <<X
<?xml version="1.0"?>
<Container version="2">
  <Name>$NAME</Name>
  <Repository>$BILD</Repository>
  <Registry>https://github.com/milan941899/tvkino-erkennung/pkgs/container/tvkino-erkennung</Registry>
  <Network>bridge</Network>
  <Shell>bash</Shell>
  <Privileged>false</Privileged>
  <Support>https://github.com/milan941899/tvkino-erkennung</Support>
  <Project>https://github.com/milan941899/tvkino-erkennung</Project>
  <Overview>Erkennt Rückblick, Intro und Abspann von Serienfolgen und trägt sie über Intro Skipper in Jellyfin ein.</Overview>
  <WebUI>http://[IP]:[PORT:8098]/</WebUI>
  <ExtraParams>${EXTRA[*]}</ExtraParams>
  <Config Name="Seite" Target="8098" Default="8098" Mode="tcp" Description="" Type="Port" Display="always" Required="true" Mask="false">8098</Config>
  <Config Name="Einstellungen und Messungen" Target="/config" Default="" Mode="rw" Description="" Type="Path" Display="always" Required="true" Mask="false">$(xml "$HIER/config")</Config>
$PFADE  <Config Name="Jellyfin" Target="JELLYFIN" Default="" Mode="" Description="Adresse von Jellyfin" Type="Variable" Display="advanced" Required="false" Mask="false">$(xml "$ADRESSE")</Config>
</Container>
X
  echo "Unraid-Vorlage angelegt"
fi

docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" "${EXTRA[@]}" -p 8098:8098 -e JELLYFIN="$ADRESSE" -v "$HIER/config:/config" "${ORDNER[@]}" \
  --label net.unraid.docker.managed=dockerman --label 'net.unraid.docker.webui=http://[IP]:[PORT:8098]/' "$BILD" >/dev/null
sleep 3
docker ps --filter "name=^$NAME$" --format '{{.Names}}: {{.Status}}'
echo "Fertig. Seite: http://${IP:-localhost}:8098"
