# Vorratsschrank

Lokale Barcode-Vorratsverwaltung für Raspberry Pi Zero W mit Waveshare 3,5″ Capacitive Touch LCD (320 × 480). Die App unterstützt den GROW GM865 über UART und Scanner im USB-Tastaturmodus.

- Check-in und Check-out mit frei wählbarer Standardkategorie
- Stückzahlen, Produktbilder und Mindesthaltbarkeitsdaten lokal in SQLite und im Bildcache
- Bestandsanzeige in Home Assistant über REST oder MQTT

## Installation auf Raspberry Pi OS

Falls Git fehlt, zuerst `sudo apt install git` ausführen.

```bash
git clone https://github.com/leonsio/Vorratsschrank.git
cd Vorratsschrank
sudo bash install.sh
sudo nano /etc/barcode-vorrat/config.json
```

UART ist voreingestellt. In der installierten Konfiguration ggf. den Gerätepfad und die am Scanner eingestellte Baudrate anpassen. Details stehen unter [Scanner](#scanner). SPI und I²C werden vom Installationsskript aktiviert. Falls sie vorher deaktiviert waren, den Pi neu starten. Danach den Dienst aktivieren:

```bash
sudo systemctl enable --now barcode-vorrat
sudo journalctl -u barcode-vorrat -f
```

[config.json](config.json) im Repository enthält die Beispielwerte. Gerätespezifische Einstellungen und Zugangsdaten gehören in die installierte Konfiguration unter `/etc/barcode-vorrat/config.json`.

## Vorhandene Installation aktualisieren

Wer bisher aus einem ZIP installiert hat, klont das Repository einmal wie oben und wechselt in den Ordner `Vorratsschrank`. Bei einem vorhandenen Git-Checkout genügt `git pull --ff-only`. Anschließend bei Verwendung des Standard-Datenverzeichnisses:

```bash
sudo systemctl stop barcode-vorrat
sudo tar -czf "$HOME/barcode-vorrat-vor-update-$(date +%F-%H%M%S).tar.gz" -C / var/lib/barcode-vorrat etc/barcode-vorrat
sudo bash update.sh
```

Beim ersten Start übernimmt die App die alte SQLite-Bestandsliste nach **Ohne Kategorie** und verwendet den vorhandenen Bildcache. `update.sh` ohne Argument übernimmt die vorhandene Scanner- und Displaykonfiguration. Falls dort für einen UART-Scanner ausdrücklich `"scanner_mode": "usb"` gesetzt ist, den Wert auf `uart` ändern und den Dienst neu starten.

## Lokale Webverwaltung

`install.sh` und `update.sh` richten die Webverwaltung automatisch ein.
Im selben lokalen Netz `http://<Pi-IP>:8080` öffnen. Die IP zeigt auf dem Pi
`hostname -I`. Der Benutzer heißt `admin`. Das bei der Einrichtung erzeugte
Passwort zeigt `sudo cat /etc/barcode-vorrat/admin-password`. Es bleibt bei
Updates gültig. Die Verbindung nutzt HTTP. Den Port ausschließlich in einem
vertrauenswürdigen lokalen Netz verwenden und im Router keine Portfreigabe
einrichten.

Direkte Verbindungen aus `192.168.0.0/16` benötigen standardmäßig keine
Anmeldung und haben vollen Zugriff (auch auf Einstellungen, Logs und Backups).
Andere Clients verwenden weiterhin Benutzername und Passwort.
In `/etc/barcode-vorrat/config.json` lassen sich die Netze ändern:

```json
"web_trusted_networks": ["192.168.0.0/16", "10.0.0.0/24"],
"web_trusted_hosts": []
```

Eine leere Liste `"web_trusted_networks": []` erzwingt die Anmeldung für alle.
Fehlt der Schlüssel bei einer bestehenden Installation, gilt der Standard.
Ungültige Netzangaben deaktivieren die Ausnahme. Für die passwortlose Nutzung
die IP des Pi, seinen Hostnamen oder dessen .local-Namen verwenden.
Weitere eigene Hostnamen können explizit in `web_trusted_hosts` eingetragen
werden. Nur vertrauenswürdige Namen eintragen (Schutz vor DNS-Rebinding).
Weitergeleitete Adress-Header werden nicht zur Freigabe genutzt.
Hinter einem Reverse-Proxy die Ausnahme deaktivieren, da dessen IP sonst als
Client-IP erscheinen kann. Nach Konfigurationsänderungen
`sudo systemctl restart barcode-admin` ausführen.

- **Bestand** zeigt Produkte, Kategorien und Stückzahlen, bietet eine Suche,
  manuelle Ein- und Ausbuchungen mit Kategorie und optionalem MHD und
  exportiert den gesamten Bestand als CSV.
  Die Weboberfläche und das Touchdisplay verwenden dieselbe SQLite-Datenbank.
- Ein Klick auf den Produktnamen öffnet die **Detailansicht**. Dort kannst du
  Produktdaten ansehen und neu abrufen, Mengen pro MHD ändern, einzelne Stücke
  umbuchen und den Eintrag in eine andere Kategorie verschieben oder löschen.
  Der eigene Produktname und die typische Haltbarkeit gelten für alle Kategorien
  dieses Barcodes.
- Unter **Produktbild** kannst du ein JPEG, PNG oder WebP bis 4 MB und
  12 Megapixel hochladen. Das eigene Bild erscheint auch am Pi und in Home
  Assistant und hat Vorrang vor online gefundenen Bildern.
- **Gerät** zeigt den Status des Scanner-Dienstes und verwaltet UART, Display
  und Touch. Speichern übernimmt die Werte über einen Neustart des
  Scanner-Dienstes. Der separate Webdienst bleibt erreichbar.
- **Logs** zeigt die letzten 100 Journal-Einträge des Scanner- und Webdienstes.
  Dienst und Anzahl (1–500) sind wählbar; **Aktualisieren** lädt die neuesten
  Einträge. Die normalen Zugriffsregeln der Webverwaltung gelten auch hier. Der Webdienst
  erhält hierfür über systemd die zusätzliche Gruppe `systemd-journal`.
- Der Browser speichert Gerätewerte in `/var/lib/barcode-admin/settings.json`.
  Diese Werte haben Vorrang vor den gleichnamigen Feldern in
  `/etc/barcode-vorrat/config.json`. Für die ursprünglichen Werte den Inhalt
  der Browser-Einstellungsdatei auf `{}` setzen. Systemd übernimmt die Änderung
  über `barcode-admin-apply.path`. Der Datenpfad kommt aus `config.json`.
- Zum Ändern des Webpassworts die Datei `/etc/barcode-vorrat/admin-password`
  mit `sudoedit` bearbeiten (eine Zeile, mindestens 16 Zeichen) und
  `sudo systemctl restart barcode-admin` ausführen.

Raspberry Pi OS, WLAN und Betriebssystem-Updates werden weiterhin am Pi oder
per SSH verwaltet. Bei einem abweichenden Datenverzeichnis müssen beide
systemd-Dienste Schreibzugriff auf diesen Pfad erhalten.

## Scanner

- **USB HID** · `"scanner_mode": "usb"`, unter `scanner` den Pfad aus `/dev/input/by-id/` mit `-event-kbd` eintragen. Scanner auf Germany und Enter als Suffix einstellen. Das optionale Argument `sudo bash update.sh /dev/input/by-id/…-event-kbd` setzt den USB-Modus und deaktiviert den alten GPIO-Auslöser.
- **UART** · `"scanner_mode": "uart"`, `"uart_port": "/dev/serial0"` und die am Scanner eingestellte Baudrate unter `uart_baudrate` eintragen. `9600` im Muster ist ein Konfigurationswert. Bei GPIO-UART über `sudo raspi-config` die serielle Login-Konsole ausschalten und die serielle Hardware aktivieren. Bei USB-Seriell-Adaptern den tatsächlich zugewiesenen Port verwenden. Scanner auf CR oder LF als Abschluss konfigurieren. `uart_gap_ms` legt zusätzlich das Zeitlimit für Geräte ohne Abschlusszeichen fest (0 deaktiviert das Zeitlimit). Die App liest UART; den Lese-/Auto-Sense-Modus am Scanner einstellen.
- Der optionale GPIO-Auslöser (`scanner_gpio_trigger`, `scanner_trigger_gpio`) bleibt für den früheren Tasteranschluss verfügbar.
- Bei der Bild- und Touch-Ausrichtung gelten weiterhin `lcd_madctl`, `lcd_invert`, `touch_swap_xy`, `touch_flip_x`, `touch_flip_y`. Anschlussdetails stehen bei [Waveshare](https://www.waveshare.com/wiki/3.5inch_Capacitive_Touch_LCD).

```bash
sudo systemctl restart barcode-vorrat
sudo journalctl -u barcode-vorrat -f
```

## Bedienung

1. **Check-in** oder **Check-out** wählen. Oben steht die aktuelle Kategorie. Antippen, um vor oder zwischen Scans zu wechseln. Jede neue Scan-Sitzung startet in der unter **Einstellungen → Standardkategorie** gewählten Kategorie. Ein Wechsel im Scan-Menü gilt nur für die laufende Sitzung. Check-out bucht nur aus der gewählten Kategorie.
2. **Verwaltung** zeigt Produkte mit Bild, Name und Stückzahl. Über **Alle Kategorien** filtern und mit **Suchen** nach Name, Marke oder EAN suchen. **×** löscht den Suchbegriff. **+** fügt ein Stück hinzu. **−** oder gewöhnlicher Check-out entfernt ein Stück mit dem frühesten vorhandenen MHD, danach Stücke ohne MHD. Bei null verschwindet die Zeile.
3. Ein Produkt antippen und **Daten aktualisieren** wählen, um Name, weitere Produktdaten und Bild erneut im Hintergrund abzurufen. Die Details zeigen verfügbare Angaben wie Marke, Packungsgröße und Zutaten. Dort kannst du auch den Namen ändern oder den Bestand in dieser Kategorie löschen. Unter **MHD** steht jede Datumsgruppe mit Stückzahl. Antippen, um das Datum für jeweils ein Stück zu setzen, zu ändern oder zu leeren. Typische Haltbarkeit lässt sich separat als Anzahl Tage hinterlegen. Das Tagesdatum des Check-ins wird dafür nicht als Herstellungsdatum verwendet.
4. Unter **Einstellungen → Indizierung starten** lässt sich die Produktsuche für den gesamten aktuellen Bestand im Hintergrund erneut starten. Unter **Einstellungen** lassen sich Kategorien erstellen und umbenennen. Beim Löschen einer Kategorie werden die Stücke samt MHD nach **Ohne Kategorie** verschoben. Wird die gewählte Standardkategorie gelöscht, gilt wieder **Ohne Kategorie**. Scan- und Display-Timeout lassen sich zwischen 5 und 3600 Sekunden einstellen. Der erste Touch bei schlafendem Display weckt es.

### Produktdaten

**HTTP-Debug-Modus:** Unter WebGUI → Gerät → HTTP-Debug-Logs aktivieren und speichern (Dienstneustart). Alternativ in `/etc/barcode-vorrat/config.json` `"http_debug": true` setzen, sofern keine abweichende WebGUI-Einstellung existiert. Mit `journalctl -u barcode-vorrat -f -o cat` bzw. unter WebGUI → Logs → Scanner-Dienst erscheinen `HTTP-DEBUG`-Einträge mit einer gemeinsamen Anfrage-ID, HTTP-Methode, URL, Query-Parametern, JSON-Payload, Status, Dauer, ausgewählten Headern und JSON-Antworten (auch Jobstatus und Guthaben). Sensible Felder, Cookies, bekannte Schlüssel und Tokens werden maskiert. Lange Antworten werden in nummerierte Abschnitte geteilt (maximal 256.000 Zeichen pro JSON-Ausgabe). HTML/Bilddaten werden nur mit Größe, HTTP-Daten und Fehlermeldungen protokolliert. Der Debug-Modus ist standardmäßig aus und sollte nach der Diagnose wieder deaktiviert werden, um Journal und SD-Karte zu schonen. Er löst keine zusätzliche Produktsuche aus. Lokale Cache-Treffer erzeugen keine HTTP-Anfrage.

Optional kann die [Kwery API](https://docs.kwery.co/) für unvollständige Produktdaten genutzt werden. Zuerst werden Amazon und idealo direkt durchsucht. Erst danach wird Kwery/Amazon per GTIN genutzt; bei definitiv fehlendem, nicht verifiziertem oder unvollständigem Treffer (fehlendes nutzbares Bild) folgt Kwery/idealo. Anschließend folgen weitere Shops und Brave. Open Food Facts ergänzt Lebensmitteldaten und kann ein fehlendes Bild liefern. Ein vollständiger Treffer beendet die Händlersuche; bereits vorhandene vollständige Shop-Daten benötigen keinen kostenpflichtigen Abruf. Ein noch laufender Kwery-Job wird nicht durch einen zweiten kostenpflichtigen Job ersetzt. In `/etc/barcode-vorrat/config.json` lokal ergänzen:

```json
"kwery": {
  "enabled": true,
  "api_key": "DEIN_KWERY_API_KEY",
  "credit_limit": 900
}
```

Danach `sudo systemctl restart barcode-vorrat`. Die Integration ist standardmäßig deaktiviert. Pro abgesendeter Anfrage wird vorsorglich ein Credit im persistenten Gesamtbudget reserviert (kein Monatsreset); nur explizite Abrechnungsdaten oder reine API-Cache-Treffer geben die Differenz frei. Das ist ein konservatives lokales Limit und kein echter Kontostand. Positive GTIN-Treffer bleiben dauerhaft lokal gespeichert, Negativtreffer 30 Tage; laufende Jobs werden während der angeforderten Suche bis zu etwa zwei Minuten abgefragt; fertige Jobs ohne Inline-Ergebnisse werden über `/download` ausgelesen. Falls der Job danach noch läuft, wird dieselbe Job-ID bei einer späteren manuellen Suche (bis 72 Stunden) wiederverwendet. Der neutrale Identitätswert 0,7 bei erstmaliger Beobachtung wird akzeptiert, wenn die GTIN im Produkt exakt passt; fehlende oder abweichende GTINs werden nicht ungeprüft übernommen. Die Logs zeigen Titel, zurückgegebene GTIN, Identitätswert und Bildverfügbarkeit sowie konkrete Ablehnungsgründe. Bei HTTP 401/402 stoppt Kwery bis zum Dienstneustart. API-Schlüssel niemals ins Repository übernehmen. Die GTIN im Produkt selbst muss passen; Bilder werden ausschließlich von freigegebenen Amazon-/Idealo-CDNs geladen. Zusätzliche Produktinformationen (Hersteller, Beschreibung, Zutaten, Merkmale, Spezifikationen, Preisstand, Bewertungen, Datenstand und Vertrauenswerte) werden in getrennten `kwery_*`-Metadatenfeldern gespeichert und in WebGUI, Touch-Detailansicht und REST/MQTT ausgegeben. Preise sind historische Momentaufnahmen. Die SQLite-Datei `lookup-rate.sqlite3` enthält lokale Nutzung und Kwery-Cache; für das bestehende Produktbackup sind die Produktmetadaten in `inventory.sqlite3` enthalten.

Unter **WebGUI → Gerät → Kwery API** werden die bisherigen Job-Reservierungen, alle Daten-API-Aufrufe inklusive Statusabfragen seit Einführung des HTTP-Zählers, das lokale Credit-Budget und der letzte echte Kontostand angezeigt. Alle Zähler bleiben in `lookup-rate.sqlite3` erhalten und werden nicht monatlich zurückgesetzt. Der alte Job-Zähler bleibt erhalten; frühere HTTP-Aufrufe inklusive Polling sind nicht rekonstruierbar.

Die optionale Guthabenabfrage nutzt `GET https://api.kwery.co/v1/account/credits`. Kwery verlangt dafür einen **Dashboard-Session-JWT**, nicht den normalen API-Key ([Authentifizierung](https://docs.kwery.co/guides/authentication)). In der lokalen Kwery-Konfiguration kann zusätzlich `"dashboard_session_jwt": ""` mit einem gültigen Dashboard-Token und `"balance_interval_seconds": 3600` gesetzt werden. Das Token ist ein sensibles, kurzlebiges Zugangsmerkmal und darf nicht ins Repository, in Logs oder in die WebGUI gelangen. Es wird nicht automatisch erneuert; nach HTTP 401/403 stoppt nur die Kontostandsabfrage bis zum nächsten Dienstneustart mit gültigem Token. Ohne Token läuft ausschließlich die lokale Zählung. Das Guthaben wird standardmäßig stündlich, sobald der Suchworker frei ist, abgefragt; keine automatische Reindizierung. Der letzte gültige Kontostand bleibt bei Fehlern mit Zeitstempel sichtbar.

Optional kann nach erfolglosen Shop-Abfragen die Brave Search API genutzt werden. Sie sucht nach der exakten EAN und prüft bis zu fünf freigegebene Produktseiten auf einen explizit passenden Barcode; Such-Snippets und Bilddateinamen allein werden nicht als Nachweis akzeptiert. Danach folgt weiterhin Open Food Facts. Der Schlüssel gehört ausschließlich in die lokale `/etc/barcode-vorrat/config.json`, nicht ins Repository. Unter [Brave Search API](https://api-dashboard.search.brave.com/) einen Schlüssel erstellen und diesen JSON-Abschnitt ergänzen:

```json
"web_search": {
  "enabled": true,
  "api_key": "DEIN_BRAVE_API_KEY",
  "monthly_limit": 900,
  "allowed_hosts": []
}
```

Anschließend `sudo systemctl restart barcode-vorrat`. Die Suche ist standardmäßig deaktiviert. Das lokale Monatslimit zählt API-Versuche persistent in `lookup-rate.sqlite3` (UTC-Monat); es ersetzt kein beim Anbieter eingestelltes Ausgabenlimit. Brave bietet nach aktuellem Tarif monatlich 5 USD Guthaben; Kosten und Voraussetzungen im Dashboard prüfen. Freigegeben sind u.a. CHÀO Asia, Cocowoods und EDEKA Foodservice; weitere vertrauenswürdige öffentliche Shop-Domains können in `allowed_hosts` ergänzt werden. Unbekannte Domains und Weiterleitungen werden aus Sicherheitsgründen nicht automatisch abgerufen. Der API-Schlüssel wird nur an `api.search.brave.com` gesendet. Logs kennzeichnen verifizierte Treffer als `Websuche` mit der tatsächlichen Produktseite.

Bestand, Produktdaten, Kategorien und Timeouts liegen in `/var/lib/barcode-vorrat/inventory.sqlite3`. Der Bildcache liegt daneben unter `images/`. Die Anwendung bucht auch offline. Die App sucht im Hintergrund in der Reihenfolge Amazon → idealo → Kwery/Amazon → Kwery/idealo (falls aktiviert und erforderlich) → Kaufland → Tavato (direkter EAN-Aufruf) → Kizuna → Kocket → Dae-Yang → Brave (falls aktiviert) nach Namen und Bildern. Die letzten drei Shops werden über die öffentliche Shopify Ajax-Schnittstelle mit Prüfung des Varianten-Barcodes abgefragt. UPC-A wird für die Shops zuerst als 13-stellige EAN mit führender Null gesucht; die Originalschreibweise folgt, wenn kein vollständiger verifizierter Treffer gefunden wurde und das Zeitbudget reicht. Bei HTTP 401, 403 oder 429 wird die Quelle nicht erneut abgefragt. Datenbank und Bildcache behalten den ursprünglichen Barcode. Neben JSON-LD werden HTML-Produktdaten und Detailseiten mit ausdrücklich passender GTIN/EAN/UPC ausgewertet; die EAN im Suchfeld allein reicht nicht. [Open Food Facts](https://openfoodfacts.github.io/documentation/docs/Product-Opener/v2/products/get-product-by-code/) ergänzt fehlende Angaben und dient als Bildquelle, falls kein Shop-Bild verfügbar ist. Produktname, Namensquelle, Bildquelle und Bild-URL werden getrennt gespeichert. Die Webverwaltung zeigt diese Quellen an. Alte Bilder ohne bekannte Quelle werden als Altbestand gekennzeichnet. Mit `"shop_lookup": false` lassen sich die Shop-Abfragen abschalten. `lookup_contact` kann eine Kontaktadresse für Open Food Facts enthalten.

Der Scanner-Dienst ist der einzige Such-Worker. Ist er gestoppt, bleiben Web-Aufträge in der Warteschlange, bis er wieder läuft. Webverwaltung, Touchscreen und REST stellen Aufträge in dieselbe persistente SQLite-Warteschlange. Einzelne manuelle Refreshs haben Vorrang vor der Gesamtindizierung und erstmaligen Check-ins; laufende Anfragen werden nicht verdrängt. Nur beim erstmaligen Einbuchen einer bisher unbekannten EAN wird automatisch ein Suchauftrag erzeugt. Bestehende Produkte werden ausschließlich über die manuelle Produktaktualisierung oder die Gesamtindizierung (Touch-Einstellungen bzw. WebGUI-Bestandsübersicht) neu gesucht. Öffnen der Details, erneutes Einbuchen und Ausbuchen lösen keine Produktsuche aus. Die Warteschlange bleibt nach Neustarts erhalten; alte automatische Wiederholungen werden beim Start entfernt. Manuelle Refreshs respektieren die Anbieterpausen. Zwischen Requests an denselben Anbieter liegen mindestens fünf Sekunden. HTTP 403, 429 und 503 lösen eine mindestens 15-minütige, persistente Anbieterpause aus (längeres Retry-After wird respektiert). Ein vorhandenes Bild bleibt erhalten, falls kein neues geladen werden kann; ein bereits bekanntes Shop-Bild wird bei einem fehlgeschlagenen Shop-Abruf nicht durch Open Food Facts ersetzt. Eigene hochgeladene Bilder werden nicht überschrieben. Suchversuche, verifizierte Treffer und neue Bild-URLs werden mit EAN im Dienstprotokoll ausgegeben (`journalctl -u barcode-vorrat -f`, für die Webverwaltung `journalctl -u barcode-admin -f`). Shop-Schutzmechanismen oder Änderungen an der HTML-Struktur können Treffer verhindern. Suchkarten werden direkt auf explizite Barcode-Daten geprüft. Produktlinks mit passender GTIN oder Produkttitel werden priorisiert. Pro Marktplatz werden bis zu fünf unterschiedliche Detailseiten geprüft; das Zeitbudget pro Quelle beträgt 60 Sekunden inklusive Wartezeit (laufende Downloads können es geringfügig überschreiten). Die Protokolle zeigen geprüfte Links, fehlende oder abweichende GTIN, fehlende Titel und Bild-URLs. Bei Anbieterpausen werden betroffene Quellen übersprungen; eine erneute Suche ist ausschließlich manuell möglich. Die EAN im Suchfeld oder ein bloßer Suchtreffer genügt nicht als Produktnachweis. Wenn auf einer konkreten Produktdetailseite (Amazon, idealo, Kaufland, Tavato oder über Brave gefundener Händler) kein expliziter GTIN-Wert erkannt wird, darf eine EAN mit 12–14 Stellen auch als Teilstring im HTML-Text oder in Produktdatenattributen vorkommen. Suchfelder, Links, Navigation und Skripte werden dafür nicht ausgewertet; ein ausdrücklich abweichender Barcode verhindert die Übernahme. Titel und Bild müssen vorhanden sein. Solche indirekten Treffer werden in Logs und Namens-/Bildquelle als `(EAN-Teilstring)` gekennzeichnet. Alle strukturierten Produktquellen verwenden dieselbe GTIN-Normalisierung einschließlich führender Nullen (GTIN-8/12/13/14). JSON-LD, Kwery und Shopify erkennen auch alternative explizite Barcode-Felder sowie entsprechend benannte Produkteigenschaften; Open Food Facts prüft den zurückgegebenen Produktcode. Abweichende explizite Barcodes werden abgelehnt. Die bloße Wiederholung der Suchanfrage in einer API-Antwort zählt nicht als Produktnachweis. Ein von Null verschiedener Verpackungsindikator wird nicht ignoriert.

Beim Check-in oder Check-out erscheint sofort ein Haken für eine erfolgreiche Buchung. Bis ein Produktname verfügbar ist, steht dort die EAN. Ein Bild erscheint, sobald es lokal verfügbar ist. Die typische Haltbarkeit wird nur aus einer expliziten Anzahl Tage übernommen oder manuell eingetragen. Eine bloße EAN enthält kein MHD der Packung. Über UART übernimmt die App ein MHD, wenn das Scanergebnis einen unterstützten GS1-Datensatz mit GTIN (01) und MHD (15) enthält. Dazu muss der Scanner die GS1-Kennung und gegebenenfalls das Gruppentrennzeichen ausgeben. Beim Check-out wird dann zuerst ein Stück mit passendem Datum gesucht, danach eines ohne Datum.

## Home Assistant

REST und MQTT sind einzeln oder gemeinsam aktivierbar. Die [HACS-Integration Vorratsschrank](https://github.com/leonsio/ha-vorratsschrank) nutzt REST zum Anzeigen und Bearbeiten des Bestands sowie zum Einbuchen per iPhone-Kamera. Die nachfolgenden YAML-Beispiele dienen zur reinen Bestandsanzeige.

### REST

In `/etc/barcode-vorrat/config.json` ergänzen. Das Token ersetzen. `0.0.0.0` lauscht auf den Netzwerkschnittstellen des Pi und funktioniert bereits, wenn seine IP beim Start noch nicht zugeteilt ist.

```json
"rest": {
  "enabled": true,
  "host": "0.0.0.0",
  "port": 8765,
  "token": "EIN-LANGES-ZUFAELLIGES-TOKEN",
  "public_images": false
}
```

1. [home-assistant-rest.yaml](home-assistant-rest.yaml) in die HA-Konfiguration übernehmen und die URL auf den Pi setzen. In `secrets.yaml` `barcode_vorrat_authorization: "Bearer EIN-LANGES-ZUFAELLIGES-TOKEN"` ergänzen.
2. HA-Konfiguration prüfen und neu laden bzw. HA neu starten. Der Sensor **Barcode Vorrat Bestand** enthält die Stückzahl und die Attribute `items`, `categories`, `product_count`.
3. [home-assistant-karte.yaml](home-assistant-karte.yaml) als manuelle Karte einfügen. Abweichende Sensor-ID an beiden Stellen der Karte anpassen.

Die Endpunkte sind `GET /api/v1/inventory`, `POST /api/v1/inventory` und `GET /api/v1/images/<EAN>.jpg`. `POST` benötigt ein gültiges Bearer-Token. Für die HACS-Integration kann `public_images` auf `false` bleiben. Für die folgende ältere YAML-Karte gelten die Hinweise zu öffentlichen Bildern. REST verwendet HTTP und ist fürs Heimnetz vorgesehen. Für Bilder in der HA-Karte `public_images` aktivieren und in der Karte die Basis-URL eintragen. Die Bilder sind dann im Heimnetz ohne Token abrufbar. Das verwendete Gerät muss den Pi erreichen können. Ein über HTTPS geöffneter HA-Client benötigt auch für die Bilder eine HTTPS-Adresse.

### MQTT

Beispiel für die Pi-Konfiguration, Broker-Adresse und Zugangsdaten ersetzen:

```json
"mqtt": {
  "enabled": true,
  "host": "192.168.1.10",
  "port": 1883,
  "username": "barcode-vorrat",
  "password": "BROKER-PASSWORT",
  "tls": false,
  "topic": "barcode-vorrat",
  "device_id": "barcode_vorrat",
  "discovery": true
}
```

Die [MQTT-Integration](https://www.home-assistant.io/integrations/mqtt/) erkennt automatisch den Sensor **Vorrat Stückzahl**. Für die Liste mit Kategorien, Stückzahlen und MHD zusätzlich [home-assistant-mqtt.yaml](home-assistant-mqtt.yaml) übernehmen. Dieser Sensor heißt **Barcode Vorrat Bestand** und passt zur mitgelieferten Karte. Für Bilder zusätzlich REST aktivieren. Wenn du REST- und MQTT-Listensensor gleichzeitig anlegst, in der Karte die gewünschte Sensor-ID auswählen.

Der Pi publiziert `barcode-vorrat/summary`, `barcode-vorrat/inventory` und `barcode-vorrat/availability` mit QoS 1 und Retain. Bei mehreren Geräten `topic` und `device_id` je Gerät ändern. Für TLS `tls: true` und den TLS-Port des Brokers setzen, optional `ca_certs` als Pfad zur CA-Datei.

## Prüfung ohne Hardware

Nach Installation der Python-Abhängigkeiten laufen die Tests mit `python3 -m unittest -v`. `python3 app.py --preview --config config.json` erzeugt ein PNG des Hauptmenüs. Dazu `data_dir` in einer lokalen Konfigurationskopie auf einen beschreibbaren Testordner setzen.

## Lizenz

[MIT](LICENSE)
