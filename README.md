# tvkino-erkennung

Docker-Container für Unraid: erkennt **Rückblick, Intro und Abspann** von Serienfolgen im Vergleich der ganzen Staffel und trägt
die Zeiten über das Plugin [Intro Skipper](https://github.com/intro-skipper/intro-skipper) in Jellyfin ein.

- Videos werden nur lesend eingebunden, gemessen wird mit ffmpeg auf dem eigenen Server.
- Automatisch eingetragen werden nur sichere Zeiten. Von Hand gesetzte bleiben stehen.
- Prüfseite mit Vorschaubildern auf Port 8098. Sie hat kein Passwort und ist nur für das Heimnetz gedacht.

## Installieren und vollständig erneuern

Im Unraid-Terminal, der Jellyfin-Container muss `jellyfin` heißen:

```
mkdir -p /mnt/user/appdata/tvkino-erkennung && curl -fsSL https://codeload.github.com/milan941899/tvkino-erkennung/tar.gz/refs/heads/main | tar xz --strip-components=1 -C /mnt/user/appdata/tvkino-erkennung && bash /mnt/user/appdata/tvkino-erkennung/install.sh
```

Danach auf der Seite den API-Schlüssel aus Jellyfin eintragen. Spätere Updates gehen im Docker-Tab von Unraid oder auf der Seite über „Aktualisieren“.
