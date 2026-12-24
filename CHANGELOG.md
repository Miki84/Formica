# Änderungen

## 0.25.1
- **Infrastruktur auch für Hermes** (Schalter „auch für Hermes“ in der Karte, Standard an): Hermes bekommt die Werkzeuge über die Hermes-Bridge, mit den Rechten seines Benutzers. Der Hub prüft wie im Chat dessen Gruppen, auch je Verbindung; wer im Chat keinen Zugriff hat, hat ihn auch in Hermes nicht. Im Protokoll steht bei solchen Aufrufen „(Hermes)“. Gilt für Hermes, den Formica bereitstellt (nicht für einen verbundenen).

## 0.25.0
- **Infrastruktur (MCP-Hub)**, neue Lösung: ein eigener Container (MCP-Server, nur Standardbibliothek), über den der Chat die Infrastruktur abfragt. Mehrere Verbindungen je Art möglich (z. B. „Proxmox Keller“ und „Proxmox Firma“).
  - **Proxmox VE:** Übersicht (Cluster, Knoten, Gäste), Gäste mit Filter, Details eines Gastes (Disks, Netzwerk mit Firewall je Karte, Snapshots), Firewall-Prüfung (Gast und Netzwerkkarte), Backup-Prüfung (Jobs, Gäste ohne Job, letzte Sicherung), Speicher, Ceph, fehlgeschlagene Aufgaben, offene Updates und Zertifikate, alte Snapshots.
  - **Grafana:** Dashboards, Panels mit ihren Abfragen, aktive Alarme; **Prometheus** über die Datenquellen von Grafana (aktueller Wert oder Verlauf, zusammengefasst).
  - **LibreNMS:** Geräte (auch nur ausgefallene), aktive Alarme, Ports eines Geräts, Ereignisprotokoll.
  - **Forgejo:** Repos suchen, Dateien auflisten und lesen, Commits, Issues.
  - **Nur lesend, doppelt:** Die Tokens sollen nur Leserechte haben (PVEAuditor, Viewer, Global Read, read:repository), und der Dienst sendet ohnehin nur GET-Anfragen an fest eingebaute Pfade. Es gibt kein Werkzeug zum Starten, Stoppen oder Ändern. „Verbindung testen“ zeigt, ob ein Token mehr darf.
  - Die Tokens liegen nur in Formica und in einer Datei, die nur der Hub liest; Open WebUI und das Modell sehen sie nie.
  - Das Werkzeug „Infrastruktur“ sehen nur Admins und die gewählten Gruppen; eine Verbindung kann auf eigene Gruppen beschränkt werden. Der Hub prüft den angemeldeten Benutzer selbst (signierte Kennung von Open WebUI).
  - Jeder Aufruf wird protokolliert (Benutzer, Werkzeug, Verbindung, Parameter, Dauer, ohne Ergebnisse), in der Karte unter „Protokoll anzeigen“. Lange Antworten werden gekürzt, damit der Kontext des Modells nicht überläuft.

## 0.24.0
- **Datenschutz-Prüfung** (neue Lösung, Microsoft Presidio mit deutschem spaCy-Modell, läuft auf diesem Server):
  - Der Filter „Formica Datenschutz“ in Open WebUI (für alle Modelle, auch Hermes) schickt, was ein Benutzer schreibt, vor dem Modell an die Prüfung. Gefundene Daten werden durch Platzhalter ersetzt, z. B. `<IBAN>`, `<PERSON>`, `<E-MAIL>`; der Benutzer sieht im Chat, was maskiert wurde.
  - Datenarten: Namen, Orte, Firmen, E-Mail, Telefon, IBAN (mit Prüfziffer), Kreditkarte (Luhn), IP, Steuer-ID, USt-IdNr., Ausweis- und SV-Nummer, Geburtsdatum, Links; Schwelle und „nie maskieren“-Liste (z. B. Firmenname) einstellbar.
  - Modi: aus, nur melden, maskieren, maskieren und sperren (Nachrichten mit erkannter Prompt-Injection werden abgelehnt). Für alle, für Admins und je Gruppe; bei mehreren Gruppen gilt die strengste. Bei Ausfall der Prüfung: durchlassen oder ablehnen.
  - Prompt-Injections über Muster (deutsch und englisch), eigene Muster ergänzbar.
  - „Auch für MyrmidLM bereitstellen“: die Prüfung auf einem Port dieses Servers mit Token, für den Prüfhaken von MyrmidLM (ab 2.31.0). Dann werden auch Anfragen geprüft, die direkt an MyrmidLM gehen.
  - Grenzen: hochgeladene Dokumente und Antworten von Werkzeugen werden nicht geprüft.
- **Langfuse** (neue Lösung, v4, MIT-Lizenz) mit eigenen Datenbanken (PostgreSQL, ClickHouse, Redis, MinIO), Oberfläche über Caddy (Port 3300 oder Subdomain `langfuse`). Organisation, Projekt, Schlüssel und der erste Benutzer werden beim ersten Start angelegt; die Anmeldung steht in der Karte.
  - Der Filter „Formica Langfuse“ meldet jede Antwort im Hintergrund (OpenTelemetry): Modell, Dauer, Token, Chat, Benutzer; wahlweise ohne oder mit Frage und Antwort (nach der Datenschutz-Prüfung), nur für gewählte Gruppen, Benutzer mit E-Mail, nur als Kennung oder ohne.
- Formica pflegt beide Filter bei jedem „Übernehmen“ in Open WebUI (anlegen, Einstellungen, für alle Modelle einschalten, beim Abschalten entfernen).

## 0.23.0
- **Whisper über das Modell-Backend:** Die Lösung „Whisper“ hat eine Quelle: „Container hier“ (wie bisher, speaches auf der CPU dieser VM) oder „über das Modell-Backend“. Dann nutzt Open WebUI die Spracherkennung des Backends (`/v1/audio/transcriptions`, OpenAI-Schnittstelle) mit dessen Adresse und Key, der Whisper-Container entfällt. Mit MyrmidLM ab 2.29.0 läuft Whisper so auf einer GPU eines Hosts; Modell und Gerät wählt man dort auf der Host-Karte unter „Spracherkennung“.

## 0.22.1
- Hindsight: Denkaufwand des Sprachmodells auf „niedrig“ (`HINDSIGHT_API_LLM_REASONING_EFFORT=low`). Fakten herausziehen und Zusammenfassen sind Routinearbeit; langes Nachdenken kostet dort nur Zeit.

## 0.22.0
- **Hermes für Claude Code, OpenCode und andere MCP-Programme** (Hermes-Karte, „Für andere Programme“, abschaltbar, für gewählte Gruppen):
  - MCP-Adresse `https://<Chat-Adresse>/formica-hermes/mcp` mit den Werkzeugen `hermes_fragen` (Auftrag an den eigenen Hermes; dauert er länger als knapp eine Minute, kommt eine Auftragsnummer), `hermes_ergebnis` und `hermes_neues_gespraech`. Hermes behält den Verlauf je Benutzer.
  - Anmeldung mit dem persönlichen API-Schlüssel aus Open WebUI (nach der üblichen Anmeldung mit Microsoft 365). Die Bridge fragt Open WebUI, wem der Schlüssel gehört und in welchen Gruppen er ist, und arbeitet mit dessen eigenem Hermes-Profil, seinen Verbindungen und seinem Gedächtnis.
  - Formica schaltet dafür die API-Schlüssel in Open WebUI frei, erlaubt ihnen aber nur „wer bin ich“ (`/api/v1/auths`, `/api/v1/groups`): Mit einem solchen Schlüssel lässt sich sonst nichts in Open WebUI tun.
  - Dateien, die Hermes erzeugt, kommen als vollständige Links zurück.

## 0.21.0
- Hermes-Karte: **„Trennung prüfen“**. Formica prüft technisch, was die Arbeitscontainer der Benutzer wirklich haben, statt sich auf das Verhalten des Modells zu verlassen:
  - je Container die eingebundenen Ordner (nur der eigene Arbeitsordner erlaubt), Netzmodus, Speicher und CPU, ob er privilegiert läuft;
  - ein Netztest aus Sicht eines Arbeitscontainers (gleiche Netzeinstellung): Internet direkt und über IPv6, der Hermes-Proxy mit einer freigegebenen und einer gesperrten Adresse, das Gateway des Servers, das Sprachmodell und DocuWare direkt, die Dienste von Formica (Datenbanken, Open WebUI, Bridge, Hindsight, Werkzeuge).
  - Ergebnis mit „erwartet“ und „Ergebnis“ je Ziel, Auffälligkeiten oben; als JSON unter `stack/reports/` gespeichert und herunterladbar (z. B. als Nachweis).
- Keys, Secrets, Passwörter und Tokens: unsichtbare Zeichen beim Speichern entfernen (Steuerzeichen und Escape-Folgen aus dem Terminal, geschützte und unsichtbare Leerzeichen, Zeilenumbrüche). Formica meldet, in welchem Feld es welche gab. Solche Zeichen kommen beim Kopieren gern mit und führen sonst zu rätselhaften 401-Fehlern.

## 0.20.0
- Ausschreibungs-Radar: **Bauprojekte** aus Presse und Nachrichten, auch von privaten Bauherren und bevor etwas ausgeschrieben ist.
  - Quellen: Suchmuster (z. B. „Neubau Logistikhalle“, „Parkhaus geplant“, „neues Gewerbegebiet“, „Möbelhaus Neubau“) je gewählter Region über SearXNG (Nachrichten des letzten Monats), dazu beliebige RSS-Feeds (Regionalzeitungen, Wirtschaftsförderungen, IHK, Presseportal). Suchmuster, Feeds, Regionen (vorbelegt: Hessen, Thüringen, Nordrhein-Westfalen, Niedersachsen) und Abstand sind in der Radar-Karte einstellbar.
  - Das Sprachmodell prüft jede Meldung: Ist das ein konkretes Bauvorhaben? Es zieht Bauherr, Entwickler, Art, Ort, Größe, Investition, Stand, Zeitplan und Planer heraus, schätzt den Folgebedarf (z. B. Parkhaus bei einem neuen Möbelhaus, als Einschätzung gekennzeichnet) und bewertet gegen das Unternehmensprofil. Meldungen zum selben Projekt werden zusammengeführt, der Stand folgt der neuesten.
  - Portal: neuer Reiter „Bauprojekte“ mit Filtern, Quellen je Projekt, Status und Notiz, Tiefenprüfung durch Hermes (Beteiligte, Stand, Bedarf, nächster Schritt).
  - Chat und Hermes: `radar_projekte` und `radar_projekt_details`; `radar_recherche` arbeitet auch für Projekte.
  - Gespeichert werden nur Überschrift, Link und eine eigene Zusammenfassung, keine Artikeltexte.

## 0.19.1
- Hindsight flutet das Modell-Backend nicht mehr. Ab Werk schickt Hindsight bis zu 32 Anfragen gleichzeitig an das Sprachmodell; das ist für Cloud-Anbieter gedacht und belegt auf einem eigenen Cluster alle Plätze, sodass Chat und Hermes warten. Formica begrenzt das jetzt auf **2 gleichzeitig** (einstellbar in der Hindsight-Karte, „gleichzeitig“): Speichern höchstens halb so viele, Zusammenfassen 1, Zeitlimit je Anfrage 5 Minuten statt 2.

## 0.19.0
- Embeddings auf der **NVIDIA-GPU dieses Servers**: neue Option unter Einstellungen → Embeddings („Auf der NVIDIA-GPU dieses Servers rechnen“). Der Embeddings-Container läuft dann mit dem CUDA-Image von llama.cpp und lädt das ganze Modell auf die Grafikkarte. Gleiches Modell (bge-m3), die Dokumente müssen nicht neu indexiert werden.
  - Formica prüft vor dem Übernehmen, ob Docker die GPU kennt (NVIDIA-Treiber und Container Toolkit), und sagt sonst, was fehlt.

## 0.18.1
- Umfeld-Recherche liest jetzt auch **PDFs und Office-Dateien** (z. B. Ratsvorlagen, Beschlüsse, Haushaltspläne) über Docling, bis 30 MB je Datei. Dafür muss Docling in Formica eingeschaltet sein (Standard).

## 0.18.0
- Tiefenprüfung mit **Umfeld-Recherche**: neue Werkzeuge `radar_recherche` und `radar_recherche_lesen`.
  - Das Radar sucht selbst über SearXNG (Lösung „Websuche“) nach Presse, Ratsbeschlüssen, Planer und Auftraggeber und liest die Seiten. Hermes wählt nur unter den nummerierten Treffern.
  - Die Suchbegriffe bildet das Radar aus der Ausschreibung, Seiten kommen nur aus den Treffern, Adressen im Firmennetz (auch über Weiterleitungen) sind gesperrt. Eine fremde Seite kann Hermes damit nicht dazu bringen, Daten aus Mails oder DocuWare nach außen zu geben. Der Hermes-Proxy bleibt so eng wie bisher.
  - Die Analyse hat einen neuen Abschnitt „Umfeld“ mit Quelle je Aussage. Abschaltbar in der Radar-Karte.

## 0.17.1
- Tiefenprüfung: `oeffentlichevergabe.de` (die Bekanntmachung selbst) ist für Hermes immer freigegeben. Der Auftrag an Hermes sagt jetzt ausdrücklich, dass er nur die Links der Ausschreibung nutzen soll und keine Suchmaschinen oder anderen Portale.

## 0.17.0
- Ausschreibungs-Radar: **Tiefenprüfung durch Hermes**.
  - Im Portal „Hermes prüfen lassen“ (für Benutzer mit Schreibrecht): Der eigene Hermes des Benutzers holt die Angaben, lädt die Vergabeunterlagen von der Plattform, liest Leistungsverzeichnis und Baubeschreibung und schreibt eine Kurzanalyse: Projekt, Leistungsumfang (Stahlbau-Tonnage, Fassade, Lose), Termine, Anforderungen (Eignung, EN 1090, Sicherheiten, Vertragsstrafen), Risiken, Empfehlung, Quellen.
  - Die Analyse sieht das ganze Team im Portal (Markierung „geprüft“ in der Liste), auch im Chat über `radar_details`. Prüft Hermes im Chat selbst, speichert er das Ergebnis mit `radar_analyse_speichern`.
  - Der Auftrag an Hermes ist in der Radar-Karte änderbar. Höchstens zwei Prüfungen gleichzeitig.
  - „Vergabeplattformen für Hermes freigeben“: Der Hermes-Proxy darf die Plattformen erreichen, auf die die Ausschreibungen verlinken (genau diese Hosts, keine ganzen Domains). Das Radar pflegt die Liste selbst, der Proxy liest sie ohne Neustart.
  - Braucht Hermes in Formica mit eigenem Arbeitscontainer je Benutzer.

## 0.16.0
- Ausschreibungs-Radar im Chat und für Hermes: neues Werkzeug **„Ausschreibungs-Radar“**.
  - `radar_suche` (Text, Kategorie, Bundesland, Mindest-Score, Status, Frist bis, veröffentlicht ab, Sortierung), `radar_details` (Beschreibung, Bewertung, Unterlagen-Links), `radar_uebersicht` (Anzahlen nach Kategorie, Bundesland, Status) und `radar_status` (Status und Notiz setzen, nur mit Schreibrecht).
  - Jeder Treffer hat einen Link, der die Ausschreibung direkt im Portal öffnet.
  - Rechte wie im Portal: In Open WebUI sehen nur die Lesegruppen das Werkzeug. Hermes bekommt die Werkzeuge über die Hermes-Bridge, die dem Radar den Benutzer nennt; ohne Gruppe sieht Hermes das Radar gar nicht. Gruppen aus Entra werden mit Untergruppen berücksichtigt und alle zehn Minuten abgeglichen.
  - Abschaltbar in der Radar-Karte („im Chat und für Hermes“).

## 0.15.2
- Ausschreibungs-Radar: Einstellungen aus Formica wirken jetzt auch rückwirkend.
  - Geänderte Kategorien, Mindestwert, „nur Bauleistungen“ oder Ausschlusswörter lesen den ganzen Zeitraum mit dem neuen Filter neu ein. Was nicht mehr passt, verschwindet; Ausschreibungen mit Status oder Notiz bleiben. Vorhandene Bewertungen bleiben erhalten.
  - Ein geändertes Unternehmensprofil, Modell oder geänderte Kategorienamen lassen alle Ausschreibungen neu bewerten.

## 0.15.1
- Ausschreibungs-Radar, geprüft mit den echten Exporten eines Tages (1.180 Bekanntmachungen):
  - Vertragsänderungen ohne Kennzeichnung blieben bisher drin, jetzt wie Zuschläge außen vor.
  - Ort und Bundesland kommen vom Ausführungsort statt von der Adresse des Auftraggebers (die Vergabestelle sitzt oft woanders).
  - Neu: **nur Bauleistungen** (vorbelegt). Damit fallen Planungs-, Reinigungs- und Lieferaufträge heraus, die nur wegen eines Suchworts passten.
  - Neu: **Ausschließen**: Wörter im Titel, die eine Ausschreibung verwerfen (vorbelegt: Reinigung, Begrünung).

## 0.15.0
- Neue Lösung **Ausschreibungs-Radar**: öffentliche Ausschreibungen aus ganz Deutschland, gefiltert und vom Sprachmodell bewertet, in einem eigenen Portal unter `/radar/`.
  - Quelle: Bekanntmachungsservice (oeffentlichevergabe.de, Datenservice Öffentlicher Einkauf). Er enthält alle deutschen Bekanntmachungen, national und EU-weit, als offene Daten ohne Anmeldung. Abruf je Veröffentlichungstag (OCDS), Fristen, Schätzwerte und Links zu den Vergabeunterlagen ergänzend aus den eForms-Daten.
  - Kategorien frei editierbar: Name, CPV-Codes (Anfang genügt) und Suchbegriffe (auch in zusammengesetzten Wörtern). Vorbelegt: Stahlbau, Modulbau, Parkhausbau, Hallenbau, Brückenbau, Fassade, Generalunternehmer. Mindestwert einstellbar (vorbelegt 100.000 €); Ausschreibungen ohne Wertangabe bleiben drin. Zuschläge bleiben außen vor.
  - Bewertung jeder Ausschreibung durch das Modell gegen ein Unternehmensprofil: Score 0 bis 100, Zusammenfassung, Begründung, Planer, Leistungsumfang, Stahlbau-Anteil.
  - Portal: Filter nach Kategorie, Bundesland, Score, Status und offener Frist, Detailansicht, Status (neu, interessant, in Bearbeitung, angeboten, abgelehnt) mit Notiz und wer ihn gesetzt hat.
  - Zugriff über die Anmeldung von Open WebUI: Gruppen, die lesen, und Gruppen, die Status setzen (bei Entra-Anmeldung die Gruppen aus Entra). Admins immer.
  - Daten im Volume `radar_data`, wird mitgesichert.

## 0.14.8
- Hermes mit DocuWare/Microsoft 365: Hermes hält pro Dienst eine Verbindung für den ganzen Hermes-Dienst und kennt nur die Werkzeuge vom Zeitpunkt seines Starts. Ein neuer Chat half deshalb nicht, wenn sich jemand erst danach erstmals verbunden hatte.
  - Ruft Hermes nach der Anmeldung den Platzhalter „…_verbinden“ auf, schickt die Bridge jetzt die MCP-Meldung `tools/list_changed`. Hermes lädt die echten Werkzeuge daraufhin sofort nach, ohne Neustart und ohne neuen Chat.

## 0.14.7
- Sicherheit → Internet für Hermes: neuer Knopf **„Zuletzt gesperrte Adressen“**. Er zeigt, was der Egress-Filter in den letzten 72 Stunden abgewiesen hat (ohne Adressen im Firmennetz und ohne bereits erlaubte), mit Anzahl der Versuche. „Freigeben“ trägt die Domain oder ihre Hauptdomain in die Liste der zusätzlichen Domains ein. Gilt für Hermes und seine Arbeitscontainer.

## 0.14.6
- Paketquellen („Internet: nur Paketquellen“): `release-assets.githubusercontent.com` ist erlaubt. Von dort lädt GitHub Release-Dateien inzwischen herunter, zum Beispiel Python-Pakete, die Hermes für Plugins braucht. Bisher scheiterten solche Downloads mit „tunnel error“.

## 0.14.5
- Die eigentliche Ursache für Hermes ohne Hindsight: Formica installierte das Hindsight-Plugin ohne Rückfrage-Terminal. Hermes überspringt dann stillschweigend die Python-Pakete des Plugins.
  - „Hermes einrichten“ installiert das Plugin jetzt mit `--yes-deps`.
  - Bestehende Installationen ohne Pakete werden einmal neu installiert, mit freiem Internet. Hermes legt die Pakete dauerhaft unter `/opt/data/installs` ab.
  - Der Reparaturschritt aus 0.14.4 entfällt dafür.

## 0.14.4
- Korrektur zu 0.14.3: Der Weg über `PYTHONPATH` wirkt nicht, weil Hermes seine Python-Umgebung abschottet und die Variable verwirft. Er ist wieder entfernt.
- Stattdessen führt „Hermes einrichten“ (mit freiem Internet) vor jedem Start von Hermes dessen eigene Reparatur `hermes pm repair` aus. Hermes legt die Plugin-Pakete, etwa für Hindsight, damit dauerhaft unter `/opt/data/installs` ab und findet sie beim Start fertig vor. Das Ergebnis steht im Protokoll von „Hermes einrichten“.

## 0.14.3
- Behoben: Hermes nutzte Hindsight nicht. Es legte nie eine Bank an und meldete „dependencies missing“.
  - Ursache: Die Python-Pakete des Hindsight-Plugins baut Hermes bei jedem Start neu auf. Hinter dem eingeschränkten Netz schlägt das fehl („install out of sync“).
  - Jetzt lädt „Hermes einrichten“ (mit freiem Internet) die Pakete von PyPI und prüft dabei die Prüfsummen: `hindsight-client`, `hindsight-embed` und nur die Abhängigkeiten, die Hermes selbst fehlen. Sie liegen dauerhaft in `/opt/data/formica-pylib`, und Hermes bekommt sie über `PYTHONPATH`.

## 0.14.2
- Hermes mit Arbeitscontainer: Hermes erfährt, dass er Dateien für den Benutzer unter `/workspace` speichern muss. Dateien etwa in `/tmp` liegen nur im Container und lassen sich nicht übergeben.
- Nennt Hermes trotzdem eine Datei, die sich nicht übergeben lässt, zeigt der Chat statt der rohen Zeile „MEDIA:/tmp/…“ einen Hinweis, wie man die Datei doch noch bekommt.
- Die Dokumentvorschau (PDF-Umwandlung) ist aus dem Arbeitscontainer auch bei „nur Paketquellen“ erreichbar.

## 0.14.1
- Hermes mit DocuWare/Microsoft 365: Direkt nach der Anmeldung holt die Bridge die echte Werkzeugliste des Dienstes. Neue Chats aller Benutzer kennen die Werkzeuge damit sofort, auch schon vor deren eigener Anmeldung.
- Wer in einem Chat verbunden hat, der vor der Anmeldung begonnen wurde, bekommt beim Platzhalter „…_verbinden“ jetzt eine klare Antwort: verbunden, bitte einen neuen Chat beginnen. Bisher kam die verwirrende Meldung „unbekanntes Werkzeug“.

## 0.14.0
- **Hermes mit DocuWare und Microsoft 365**, je über eine eigene App-Registrierung für Hermes. Die App ist getrennt von der für Open WebUI sperrbar und in den Protokollen erkennbar.
  - **Einrichtung:** DocuWare-Karte und M365-Karte, Feld „App für Hermes“, mit Client-ID und Secret. Die Umleitungs-URL steht jeweils dabei.
  - **Anmeldung:** Jeder Benutzer meldet sich einmal an. Beim ersten Wunsch schickt Hermes ihm einen Link (`/formica-hermes/oauth/<dienst>/start`). Die Anmeldung läuft im Browser mit PKCE. Formica prüft dabei über Open WebUI, dass der Browser dem Benutzer gehört, dessen Hermes-Profil verbunden wird.
  - **Zugänge:** Die Hermes-Bridge verwahrt sie in einem eigenen Volume, das nur sie selbst sieht, und erneuert sie automatisch. Hermes erreicht DocuWare und Microsoft 365 über die Bridge mit einem Schlüssel, der an sein Profil gebunden ist. Die Bridge hängt den Zugang des Benutzers an. Hermes und die Arbeitscontainer sehen nie einen Zugang.
  - **Werkzeuge und Regeln** sind dieselben wie in Open WebUI: DocuWare nur lesend, mit Suche, Auswertung und PDF. Microsoft 365 nach den eingestellten Bereichen, mit denselben Regeln des Wächters: Entwürfe ja, Senden nur an sich selbst.
  - **Verwaltung:** Die Hermes-Karte zeigt unter „Benutzerprofile“, wer verbunden ist. „Trennen“ löscht einen Zugang.
  - **Voraussetzung:** „eigener Arbeitscontainer je Benutzer“ oder Hermes ohne Terminal. Sonst kämen Benutzer über die Shell an die Profile anderer.

## 0.13.6
- Arbeitscontainer: Die Dateiwerkzeuge von Hermes dürfen jetzt in `/workspace` schreiben. Das Hermes-Image erlaubt Schreiben nur unter `/opt/data`, weshalb Hermes auf die Shell ausweichen musste.

## 0.13.5
- Behoben: Mit eingeschränktem Internet („nur Paketquellen“) startete kein Arbeitscontainer. Docker brach mit Code 125 ab, ohne Meldung im Log.
  - Ursache: Hermes reicht die Proxy-Einstellungen des Arbeitscontainers auch an seinen Docker-Befehl weiter. Der schickte dadurch die Verbindung zum Docker-Dienst der Arbeitscontainer über den Egress-Filter, und der lehnt interne Ziele ab.
  - Der Docker-Dienst ist jetzt vom Proxy ausgenommen.

## 0.13.4
- Arbeitscontainer: Formica übergibt dem Docker-Dienst der Arbeitscontainer auch das kleine Image `hello-world`. Damit prüft Hermes vor jedem Containerstart den Docker-Dienst. Ohne das Image versuchte er es jedes Mal aus dem Internet zu laden, was mit gesperrtem Netz scheitert und den Start verzögert.

## 0.13.3
- Behoben: Dienste, die Formicas eigenen Code ausführen (Hermes-Bridge, DocuWare, Microsoft-365-Wächter und -Dokumente, Egress-Filter), liefen nach einem Formica-Update mit dem alten Code weiter, bis sich zufällig ihre Einstellungen änderten. Formica erkennt neuen Code jetzt und startet diese Dienste beim „Übernehmen“ neu. Das betraf auch die Korrekturen aus 0.13.2.

## 0.13.2
- Hermes-Bridge: Anfragen aus Open WebUI werden für Hermes bereinigt. Rollen wie „developer“ werden zu Systemanweisungen, Werkzeugergebnisse und leere Antwort-Platzhalter am Ende fallen weg. Hermes nimmt die letzte Nachricht als neue Frage und meldete sonst „No user message found in messages“.
- Lehnt Hermes eine Anfrage ab, schreibt die Bridge den Grund und den Aufbau der Nachrichten (Rollen und Arten, ohne Inhalt) in ihr Log.

## 0.13.1
- Klarere Meldung, wenn bei Hindsight kein Modell gespeichert ist. Sie sagt jetzt, auf welcher Karte man es einträgt und dort speichert.

## 0.13.0
- **Hermes: eigener Arbeitscontainer je Benutzer** (Hermes-Karte → „Terminal, Code, Dateien“ → „eigener Arbeitscontainer je Benutzer“): Shell, Code-Ausführung und Dateiwerkzeuge von Hermes laufen für jeden Benutzer in einem eigenen Container.
  - Die Container laufen in einem eigenen Docker-Dienst von Formica (`hermes-sandbox`, Docker-in-Docker), nicht im Docker des Servers.
  - Jeder Container sieht nur den Arbeitsordner seines Benutzers, nicht die Ordner anderer und nicht die Daten von Hermes (Schlüssel, Gedächtnis, Profile).
  - Die Container laufen ohne Linux-Capabilities, ohne Rechteausweitung und mit Grenzen für Arbeitsspeicher und CPU je Benutzer.
  - Internet wie unter Sicherheit eingestellt: frei, nur Paketquellen über den Filter, oder gesperrt (dann ganz ohne Netz).
  - Dateien, die Hermes im Container erzeugt (`/workspace/…`), kommen wie bisher als Download in den Chat.
  - Formica lädt das Image der Arbeitscontainer selbst und übergibt es dem Docker-Dienst, der deshalb kein Internet braucht.
  - Unbenutzte Container hält Formica nach einstellbarer Zeit an (Standard 2 Stunden). Beim nächsten Befehl starten sie wieder, Dateien und installierte Pakete bleiben.
  - Damit lässt sich „Terminal, Code, Dateien“ auch für alle Benutzer freigeben.
  - Standardmäßig aus.
  - Hinweis: Der Docker-Dienst der Arbeitscontainer läuft privilegiert. Ein Ausbruch erfordert aber erst einen Ausbruch aus dem Arbeitscontainer.

## 0.12.3
- OpenUI (Interaktive Antworten): Formica ergänzt die Anweisungen des Werkzeugs. Hat das Modell eine interaktive Ansicht erzeugt, schreibt es deren Inhalt nicht noch einmal als Text darunter, sondern nur ein, zwei Sätze und Links wie den Excel-Download. Bisher kamen Tabellen und Zahlen oft doppelt. Wird beim nächsten „Übernehmen“ in Open WebUI aktualisiert.

## 0.12.2
- DocuWare-Karte: neuer Schalter **„in jedem neuen Chat eingeschaltet“**, standardmäßig an, wie bei Microsoft 365. Bisher musste jeder Benutzer DocuWare in jedem Chat selbst einschalten. Bei der App-Registrierung wird DocuWare erst eingeschaltet, wenn die Anmeldung in Open WebUI eingerichtet ist.

## 0.12.1
- Anmeldung mit Microsoft: Namen im Format „Nachname, Vorname“ (so liefert Entra oft den Anzeigenamen) stellt Formica in Open WebUI auf „Vorname Nachname“ um. Bisher begrüßte Open WebUI mit „Hallo, Nachname,“. Das gilt für bestehende Benutzer beim „Übernehmen“ und für neue Benutzer spätestens zwei Minuten nach ihrer ersten Anmeldung.

## 0.12.0
- **DocuWare-Dokument als PDF:** Mit dem neuen Werkzeug `docuware_datei` stellt das Modell ein DocuWare-Dokument als PDF-Datei im Chat bereit, zum Beispiel ein Werkszeugnis. Der Download-Link läuft über „Dateien erzeugen“, ist 7 Tage gültig (einstellbar) und wird danach gelöscht. Voraussetzung: die Lösung „Dateien erzeugen“ ist eingeschaltet. Höchstens 30 MB pro Dokument.
- **Anhänge für Outlook-Entwürfe:** Das neue Werkzeug `formica-anhang-hinzufuegen` stellt der Microsoft-365-Wächter bereit. Es hängt Dateien mit Formica-Download-Link an einen eigenen Entwurf, etwa ein Werkszeugnis aus DocuWare oder eine Excel-Auswertung. Es nimmt nur Entwürfe und nur Formica-Links, höchstens 25 MB pro Datei (größere Dateien über eine Upload-Sitzung). Gesendet wird weiterhin nur vom Benutzer selbst in Outlook. Voraussetzung: Entwürfe erlaubt (M365-Bereich „Mails schreiben“) und „Dateien erzeugen“ eingeschaltet.

## 0.11.7
- **Start-Skill „DocuWare-Auswertung“**: Summen und Anzahlen aus DocuWare, gruppiert nach einem Indexfeld, für jede Abteilung und Gesellschaft. Beispiele sind Kosten pro Kostenstelle, Projekt, Lieferant oder Gesellschaft.
  - Das Modell klärt Zeitraum, Datumsfeld, netto oder brutto und Belegart, sucht Archiv und Felder selbst und rechnet mit docuware_auswertung.
  - Das Ergebnis ist eine Tabelle mit der Grundlage der Auswertung, den größten Belegen als Links zum Nachprüfen und den Auffälligkeiten, auf Wunsch auch als Excel-Datei.
  - Wiederkehrende Auswertungen schlägt das Modell als Prompt-Vorlage vor.
  - Der Skill wird beim nächsten „Übernehmen“ in Open WebUI angelegt.

## 0.11.6
- docuware_auswertung: Mit `top` (höchstens 10) liefert die Auswertung pro Gruppe zusätzlich die größten Belege mit Betrag, Titel, Datum und Link. So lassen sich auffällige Summen sofort nachprüfen.

## 0.11.5
- DocuWare: Ein Chat sprengt den Kontext des Modells nicht mehr, auch wenn das Modell statt der Auswertung viele Suchen hintereinander startet.
  - Jede Suche liefert höchstens etwa 3.000 Tokens, standardmäßig 10 und höchstens 25 Treffer, kompakt formatiert.
  - Ein Dokument liefert standardmäßig 8.000 Zeichen Text.
  - Nach etwa 60.000 Zeichen Such- und Dokumentergebnissen innerhalb von 10 Minuten lehnt der Dienst weitere Suchen für diesen Benutzer ab und verweist auf docuware_auswertung.
- docuware_auswertung versteht jetzt Archiv- und Feldnamen so, wie sie in DocuWare angezeigt werden (z. B. „Rechnungen“, „Kostenstelle“), nicht nur die internen Namen. Ein unbekanntes Feld meldet sie mit der Liste der vorhandenen Felder.
- In der Beschreibung der Suche steht ausdrücklich, dass sie nicht für Summen und Übersichten gedacht ist.

## 0.11.4
- DocuWare: neues Werkzeug **docuware_auswertung**. Es zählt und summiert direkt in DocuWare, gruppiert nach einem Feld (z. B. Kosten pro Kostenstelle in einem Zeitraum, Rechnungen pro Lieferant), und gibt nur das Ergebnis an den Chat. Bisher holte das Modell dafür alle Treffer mit allen Indexfeldern und sprengte damit den Kontext („request exceeds the context window“). Ausgewertet werden höchstens 20.000 Dokumente pro Anfrage.
- DocuWare-Suche: Die Ergebnisse sind auf eine Größe begrenzt, die in den Chat passt, und nennen die Gesamtzahl der Treffer. Mit `nur_felder` lassen sich die zurückgegebenen Indexfelder einschränken.

## 0.11.3
- „Verbindung prüfen“ (DocuWare) zeigt bei Zertifikatsfehlern Folgendes: welches Zertifikat der Server zeigt und wer es ausgestellt hat, welchen eigenen Zertifizierungsstellen Open WebUI vertraut und welche davon fehlt.

## 0.11.2
- Behoben: Mit der DocuWare-App-Registrierung spricht Open WebUI selbst mit DocuWare. Das Zertifikat auf der DocuWare-Karte galt aber nur für den DocuWare-Dienst von Formica, daher scheiterte die Einrichtung mit „unable to get local issuer certificate“. Open WebUI vertraut ihm jetzt ebenfalls.

## 0.11.1
- DocuWare-Karte: **„Verbindung prüfen“** zeigt Schritt für Schritt, ob die Anmeldung in Open WebUI eingerichtet ist, ob der DocuWare-Dienst läuft, ob Open WebUI DocuWare und den Identity Service erreicht (mit denselben Zertifikaten wie Open WebUI) und ob DocuWare Client-ID und Secret annimmt. Bei Fehlern steht dabei, was zu tun ist.

## 0.11.0
- **DocuWare mit App-Registrierung** (neu, empfohlen; DocuWare 7.11+): Jeder Benutzer meldet sich im Chat einmal selbst bei DocuWare an (Werkzeug-Symbol → DocuWare), auch per Windows/Entra, wenn DocuWare so eingerichtet ist. Kein Dienstkonto mit Sonderrechten mehr, DocuWares Rechte gelten unmittelbar. In DocuWare eine App vom Typ Webanwendung anlegen (Umleitungs-URL steht auf der Karte), Client-ID und Secret in Formica eintragen. Formica richtet die Anmeldung in Open WebUI ein (OAuth mit fester App, Erkennung des Identity Service über den DocuWare-Dienst). Bestehende Einrichtungen mit Dienstkonto bleiben, bis man umstellt.
- **Interne Zertifizierungsstellen** (Einstellungen → Zugriff und Zertifikat): Stamm- und Zwischenzertifikate der eigenen CA, als Text oder als Datei (.cer/.crt/.pem, Base64 oder DER). Open WebUI und die Dienste von Formica vertrauen ihnen zusätzlich; Formica prüft beim Speichern, ob sie lesbar sind. Ändert sich die Liste, startet Open WebUI beim „Übernehmen“ neu.
- Behoben: Der DocuWare- und der Dokumente-Dienst lasen den Inhalt einer abgewiesenen Anfrage nicht, sodass die nächste Anfrage auf derselben Verbindung scheiterte (betraf die automatische Erkennung der Anmeldung).

## 0.10.4
- DocuWare: Ein neu eingetragenes Zertifikat (eigene CA) startet den DocuWare-Dienst beim „Übernehmen“ neu. Bisher änderte sich seit 0.10.3 nur die Datei, der Dienst lief mit der alten Liste weiter und meldete weiter „unable to get local issuer certificate“.

## 0.10.3
- DocuWare: Der Dienst prüft das Zertifikat des DocuWare-Servers jetzt mit einer aktuellen Liste der Zertifizierungsstellen, ergänzt um die Kette des in Formica hochgeladenen Firmenzertifikats und die eigene CA aus den DocuWare-Einstellungen. Behebt „unable to get local issuer certificate“, wenn der DocuWare-Server sein Zwischenzertifikat nicht mitschickt oder die Stammstelle neu ist (z. B. SwissSign 2022).

## 0.10.2
- DocuWare: Ein Chat-Benutzer wird nie dem Dienstkonto zugeordnet, auch wenn das Dienstkonto in DocuWare dieselbe E-Mail-Adresse trägt (sonst bekäme er dessen Rechte bzw. die Anmeldung scheiterte mit „Invalid user credentials“). Haben mehrere DocuWare-Benutzer dieselbe E-Mail-Adresse, bricht Formica mit einer klaren Meldung ab, statt den ersten Treffer zu nehmen.

## 0.10.1
- Microsoft 365: Ändern sich die Bereiche (z. B. „Entwürfe anlegen“ eingeschaltet), registriert Formica Open WebUI neu beim Microsoft-365-Server. Sonst fragte Open WebUI bei der Anmeldung weiter nur die alten Leserechte an, und das Anlegen von Entwürfen scheiterte mit 403 (Mail.ReadWrite fehlt im Token). Die Benutzer verbinden sich danach einmal neu.

## 0.10.0
- **Microsoft 365: Mail-Entwürfe und Senden an sich selbst** (Schalter auf der Karte, Standard aus; braucht zusätzlich `Mail.ReadWrite` und `Mail.Send`). Antworten, Weiterleitungen und neue Mails an andere legt das Modell nur als Entwurf im Ordner Entwürfe des Benutzers ab; er prüft und sendet selbst in Outlook. Senden darf das Modell nur an die eigene Adresse des Benutzers.
- Neuer Dienst **m365guard** zwischen Open WebUI und dem Microsoft-365-Server: prüft jeden schreibenden Aufruf. send-mail nur, wenn alle Empfänger (An, Cc, Bcc) die eigene Adresse sind (laut Microsoft Graph, /me); send-draft-message nur für Entwürfe an sich selbst; update-mail-message nur für Entwürfe; alle anderen schreibenden Werkzeuge werden abgelehnt, auch wenn sie freigeschaltet wären. Jede Entscheidung steht im Log von m365guard.
- Behoben: Die SharePoint-Werkzeuge für Sites (Bibliotheken einer Site, Elemente, Listen) waren nicht freigeschaltet, weil das Muster nur am Anfang des Werkzeugnamens prüft. Deshalb kam das Modell nicht in die Bibliotheken von Team-Sites.

## 0.9.10
- Microsoft 365: Hinweise für das Modell zu den Grenzen von Microsoft Graph bei der Mailsuche ($search nicht mit $orderby/$filter, Sortierung nur mit passendem $filter, kein contains() auf Absender, Umlaut-Schreibweisen) und zum Weg in SharePoint. Sie kommen mit dem Werkzeug „Dokumente lesen“ in jeden Chat, in dem Microsoft 365 eingeschaltet ist. Spart Fehlversuche wie SearchWithOrderBy und InefficientFilter.

## 0.9.9
- Microsoft 365: „in jedem neuen Chat eingeschaltet“ (Standard an). Bisher musste jeder Benutzer „Microsoft 365“ und „Dokumente lesen“ in jedem Chat selbst über das Werkzeug-Symbol einschalten; ohne das hatte das Modell keinen Zugriff auf Mails und Dateien und suchte stattdessen in den Wissensdatenbanken. Gilt für alle Modelle ohne eigene Werkzeug-Einstellung.

## 0.9.8
- **Microsoft 365: Dokumente lesen.** Bisher sah das Modell in OneDrive und SharePoint nur Namen und Metadaten. Jetzt holt es sich mit `get-download-url` einen kurzlebigen Download-Link (Dateien und Mail-Anhänge) und liest den Inhalt mit dem neuen Werkzeug „Microsoft 365: Dokumente lesen“ (Dienst `m365read`) als Text: PDF, Word, Excel, PowerPoint und Bilder über Docling, Textformate direkt. Lange Dokumente abschnittsweise. Es nimmt nur Links von SharePoint/OneDrive und vom Microsoft-365-Dienst in Formica an; Zugangsdaten liegen dort keine, der Link trägt die Rechte des Benutzers. Die Werkzeugbeschreibung erklärt dem Modell auch den Weg zu SharePoint-Bibliotheken (Site-ID → Bibliotheken → Ordner), damit es keine IDs mehr selbst zusammensetzt.
- Der Microsoft-365-Dienst stellt Download-Links für Mail-Anhänge auf einem eigenen Port nur im internen Netz bereit (nicht über Caddy).

## 0.9.7
- Eigenes Zertifikat: Open WebUI vertraut jetzt der hochgeladenen Zertifikatskette. Ruft Open WebUI seine eigene https-Adresse auf (Anmeldung von MCP-Werkzeugen wie Microsoft 365), schlug das mit neueren Stammzertifikaten fehl, die in der CA-Liste des Open-WebUI-Images fehlen (z. B. SwissSign 2022): „self-signed certificate in certificate chain“. Formica gibt Open WebUI eine aktuelle CA-Liste plus die Kette des eigenen Zertifikats.

## 0.9.6
- Entra-Gruppen: Hinweis, warum Open WebUI je Objekt-ID eine Gruppe anlegt und wie Entra stattdessen nur die zugewiesenen Gruppen mit Namen schickt (`cloud_displayname`). Neuer Knopf „Gruppen mit ID-Namen löschen“ entfernt die automatisch angelegten Gruppen mit einer ID als Namen; andere Gruppen bleiben.
- Formica-Verwaltung: Admin- und Lese-Gruppe als Objekt-ID oder Name (Groß-/Kleinschreibung egal), damit die Anmeldung auch funktioniert, wenn Entra Gruppennamen schickt.

## 0.9.5
- Hostname: Eine eingefügte Adresse wie `https://ki.domain.de/` wird zum reinen Namen `ki.domain.de` (auch „Subdomains unter“, ohne Port und Pfad). Vorher landete `https://` doppelt in den Adressen, z. B. in der Umleitungs-URI für Entra ID. Bestehende Einstellungen werden beim Start bereinigt.

## 0.9.4
- **Start-Skill „Angebotsvergleich“**: vergleicht zwei oder mehr Lieferantenangebote (PDF, Word, Excel, Bild, Text), optional gegen eine Anfrage, und erstellt eine Excel-Datei mit den Blättern Übersicht, Positionsvergleich sowie Prüfung und Hinweise. Netto-Werte, keine erzwungenen Zuordnungen, keine Rangfolge ohne vergleichbaren Umfang. E-Mail-Entwürfe an Anforderer und Lieferanten gibt das Modell im Chat aus, solange es kein Werkzeug für Outlook-Entwürfe gibt. Wird beim nächsten „Übernehmen“ in Open WebUI angelegt.
- **Dateien erzeugen, Excel**: Geldspalten mit zwei Nachkommastellen und Währungsformat (`money_columns`, `currency`), Status- und Hinweiszellen werden eingefärbt (gelb fehlend/unklar, orange Abweichung, rot kritisch/nicht angeboten, grün erfüllt), lange Texte umbrochen.

## 0.9.3
- **Audit-Log** (Einstellungen → Sicherheit, Standard aus): Open WebUI protokolliert Anmeldungen, Änderungen und Uploads mit Benutzer, Zeit und IP; Stufe „Metadaten“ zusätzlich jede Modellnutzung (Modell, Tokens), ohne Chatinhalte. Ansehen unter Logs → „Audit-Log“. Alte Dateien löscht Formica nach der eingestellten Aufbewahrung (Standard 90 Tage). Hinweis auf Datenschutz und Betriebsrat in der Oberfläche.
- **Internet für Hermes einschränkbar** (Standard jetzt „nur Paketquellen“): Hermes läuft in einem eigenen internen Netz ohne Weg nach außen. Modell-Backend, Bildquelle und Hindsight erreicht er über Caddy, die Websuche direkt; Shell, pip, npm und git nur über den neuen Proxy „hermes-egress“ mit Liste erlaubter Domains (Paketquellen plus eigene). Adressen im Firmennetz sind gesperrt, auch über erlaubte Namen. Der Proxy protokolliert jede erlaubte und abgewiesene Verbindung. „Frei“ stellt das bisherige Verhalten wieder her.

## 0.9.2
- Aufräumen entfernt jetzt auch die Images abgeschalteter Lösungen (z. B. Open Terminal, Docling). Schaltet man eine Lösung wieder ein, lädt Formica ihr Image beim „Übernehmen“ neu. Solange der Container einer abgeschalteten Lösung noch existiert (vor dem „Übernehmen“), bleibt das Image.

## 0.9.1
- **Aufräumen**: Unter Übersicht → Updates zeigt Formica, wie viel Platz alte Images belegen, und löscht sie auf Knopfdruck, dazu den Build-Cache. Entfernt werden nur Images aus Formicas eigenen Quellen (alte Versionen von Open WebUI, Formica selbst usw.) und namenlose Altstände, nie ein Image, das ein Container noch nutzt, und nie Images anderer Software.
- **Automatisch aufräumen** (Standard an): nach „Images aktualisieren“, einmal nach jedem Formica-Update und wenn der Speicher knapp wird (unter 10 % oder 5 GB frei). Formica prüft den Speicherplatz alle 10 Minuten und meldet Engpässe als Ereignis und auf der Übersicht.

## 0.9.0
- **Open WebUI 0.13.5** (vorher 0.12.4). Das Update baut die Datenbank um (Chats werden je Nachricht gespeichert); Formica sichert vor dem Update, wenn „Sicherung vor jedem Update“ an ist. Bewusst nicht 0.14.0: frisch erschienen, mit weiterem Datenbankumbau und dem neuen Rückkanal `owui` aus dem Arbeitsrechner nach Open WebUI.
- **Open Terminal als Lösung**: ein Arbeitsrechner für das Modell im Chat (Dateien, Python, Shell, Ergebnisse im Reiter „Dateien“ neben dem Chat). Ein gemeinsamer Container im Mehrbenutzer-Modus, je Benutzer ein eigenes Linux-Konto; keine Sicherheitsgrenze zwischen den Benutzern, deshalb nur für gewählte Gruppen (leer = nur Admins). Internet wählbar: nur Paketquellen (Standard, sperrt auch das interne Netz), gesperrt oder frei. Grenzen für Arbeitsspeicher und CPU, Browser für das Modell abschaltbar (Standard aus), Desktop und Coding-Agenten aus. Die Arbeitsordner werden mitgesichert.
- Gruppen für n8n-Werkzeuge und Open Terminal werden gemeinsam aufgelöst.

## 0.8.2
- n8n: Anleitung „Werkzeug einrichten“ in drei Schritten auf der n8n-Karte, aufklappbar und nur für Admins sichtbar (nicht für Konten „Nur lesen“).

## 0.8.1
- **n8n-Workflows als Werkzeuge im Chat**: Bei der Lösung n8n lassen sich Workflows mit einem MCP Server Trigger eintragen (Name, Production URL, Bearer-Token, Gruppen, Beschreibung). Formica richtet sie in Open WebUI als Werkzeuge ein, für alle oder nur für bestimmte Gruppen (Namen werden in Open WebUI-Gruppen-IDs aufgelöst). Benutzer brauchen kein n8n-Konto und sehen nur das Werkzeug. Adressen des eigenen n8n leitet Formica intern weiter; Open WebUI schickt Name und E-Mail des Benutzers signiert mit.

## 0.8.0
- **DocuWare** (neue Lösung): Dokumente im DocuWare-Archiv im Chat suchen (Volltext, Indexfelder, Ablagedatum) und lesen (Indexwerte, erkannter Text, Link zum Öffnen in DocuWare), nur lesend. Eigener kleiner MCP-Server (Python-Standardbibliothek), den Formica in Open WebUI einbindet. Jede Anfrage läuft als der fragende Benutzer: Anmeldung über einen vertrauenswürdigen Anwendungsbenutzer im Namen des Benutzers (DocuWare im eigenen Haus ab 7.10), Zuordnung per E-Mail aus Open WebUI, signiert. Internes CA-Zertifikat hinterlegbar.

## 0.7.1
- Übersicht → Updates zeigt je Container, ob es ein Update gibt: „Update“, wenn unter demselben Tag (latest, 17, 2 …) ein neuerer Build vorliegt (lädt „Images aktualisieren“), und „neu: vX.Y.Z“ bei fest gewählten Versionen wie Open WebUI (kommt mit einem Formica-Update). Formica fragt dafür die Registries (Docker Hub, ghcr.io …) ohne etwas herunterzuladen, alle 12 Stunden im Hintergrund und bei „Prüfen“.

## 0.7.0
- **Microsoft 365** (neue Lösung): Outlook-Mails, Kalender, OneDrive und SharePoint im Chat, nur lesend. Jeder Benutzer verbindet sich einmal mit seinem Microsoft-Konto und arbeitet mit seinen eigenen, delegierten Rechten (ms-365-mcp-server, MIT, als MCP-Server in Open WebUI). Bereiche einzeln wählbar; Formica zeigt Umleitungs-URI und die nötigen Graph-Berechtigungen für die Entra-App, registriert Open WebUI beim Server und richtet die Verbindung ein. Braucht HTTPS mit vertrauenswürdigem Zertifikat.
- Geheimnisse von Lösungen (Schlüssel, Client-Geheimnis) gehen nicht mehr an den Browser.
- „Images aktualisieren“ überspringt selbst gebaute Images.

## 0.6.2
- **Werkzeuge wie bei ChatGPT/Claude** (Einstellungen → Chat → Werkzeuge): Websuche und Bilderzeugung sind in jedem neuen Chat eingeschaltet, das Modell entscheidet selbst, wann es sucht oder zeichnet (Standard für alle Modelle ohne eigene Einstellung). Abschaltbar.
- **Gedächtnis** von Open WebUI als Schalter (Standard an), je Benutzer getrennt.
- **Start-Skills**: Formica legt sechs deutsche Skills in Open WebUI an (E-Mail geschäftlich, Besprechungsprotokoll, Lastenheft mit User Stories, Entscheidungsvorlage, IT-Anwenderinformation, Excel-Kalkulation), für alle lesbar. Einmalig: danach gehören sie den Admins, Formica überschreibt nichts und stellt gelöschte nicht wieder her.
- Hermes-Bridge reicht Open WebUIs Werkzeuge nicht an Hermes weiter; Hermes nutzt seine eigenen.

## 0.6.1
- Neuer Schalter unter Einstellungen → Chat: „Code-Interpreter“ (Python im Browser, Pyodide). Standardmäßig aus, auch für bestehende Installationen: Dateien daraus lagen nur im Browser des Benutzers. Ohne ihn legen Modelle Dateien über „Dateien erzeugen“ oder Hermes auf dem Server ab.

## 0.6.0
- **Dokumentvorschau** für Hermes (neuer Baustein, Gotenberg mit LibreOffice, bei Hermes an- und abschaltbar): Word-, Excel-, PowerPoint- und ODF-Dateien von Hermes bekommen im Chat neben dem Download den Link „ansehen“ und öffnen als PDF im Browser. Die PDFs werden je Dateistand eine Woche zwischengespeichert.
- HTML-Seiten von Hermes (z. B. interaktive Diagramme) öffnen mit „ansehen“ im Browser, abgeschottet: ohne Zugriff auf die Anmeldung bei Open WebUI, ohne Netzwerkzugriffe zurück und ohne Formulare.
- Hermes kann über die Dokumentvorschau auch echte PDF-Dateien erzeugen (für Benutzer mit Terminal-Freigabe).

## 0.5.14
- Hermes-Bridge macht auch bloße Dateipfade aus Hermes' Daten zu Download-Links bzw. Bildern, wenn die Datei im Profil des Benutzers liegt. Hermes nennt Word-, Excel- oder HTML-Dateien oft nur per Pfad, statt sie mit `MEDIA:` auszuliefern.

## 0.5.13
- Hermes liefert erzeugte Dateien jeder Art (Word, Excel, PDF, HTML, Bilder) als Download bzw. Bild im Chat. Die Bridge sagt Hermes dazu, dass Open WebUI Markdown darstellt und Dateien per `MEDIA:`-Angabe ausgeliefert werden; Hermes' eigener Hinweis für API-Clients (nur Text, nur Bilder bis 5 MB, sonst Pfad nennen) passte nicht.

## 0.5.12
- Fehler behoben: Nach Änderungen an Hermes-Einstellungen (z. B. Hindsight einschalten, Bildquelle, Modell) startete Hermes nicht neu und arbeitete mit dem alten Stand weiter; das Hindsight-Plugin wurde so nie geladen. Hermes startet jetzt nach „Hermes einrichten“ neu, sobald sich etwas geändert hat.
- Hinweis bei Hindsight, wann die Bank eines Benutzers entsteht.

## 0.5.11
- Fehler behoben: Nach einem Formica-Update übernahm Caddy neue Weiterleitungen nicht (z. B. `/formica-hermes/media/` für Hermes-Bilder, `/formica-openui/`). Formica merkt sich jetzt, welche Caddy-Konfiguration geladen ist, und startet Caddy neu, sobald sie abweicht.

## 0.5.10
- Hermes-Bridge protokolliert, welche Dateien sie in den Chat stellt, welche sie nicht freigibt und warum ein Abruf scheitert (Logs → Hermes-Bridge).

## 0.5.9
- Hermes malt mit der Bildquelle von „Bilder erzeugen“ (MyrmidLM, lokaler Bilddienst oder externe API): Formica richtet in jedem Hermes-Profil das Bildwerkzeug (OpenAI-Anbieter mit eigener Adresse) ein. Neue Einstellung „Bilder“ bei Hermes: wie in Formica oder Hermes' eigene Einstellung.

## 0.5.8
- Hermes: Bilder und Dateien, die Hermes erzeugt, erscheinen jetzt im Chat. Hermes meldet sie als `MEDIA:/pfad`, was Open WebUI beim Streamen nur als Text zeigte. Die Bridge macht daraus ein Bild im Chat bzw. einen Download-Link (signiert, nur Dateien aus dem Profil des jeweiligen Benutzers, keine Schlüsseldateien). Caddy leitet dafür `/formica-hermes/media/` an die Bridge.

## 0.5.7
- „Start“ bei Lösungen und Diensten legt fehlende Container jetzt an, statt mit Meldungen wie „missing dependency hermes-init“ abzubrechen.

## 0.5.6
- Beispiele und Platzhalter in der Oberfläche einheitlich mit domain.de

## 0.5.5
- Fehler behoben: Seit 0.5.0 blieb die Übersicht leer (keine Lösungen, Dienststatus „…“), weil die Dienstliste an den Hermes-Bausteinen abbrach. Betroffen war die Anzeige, nicht der Betrieb der Dienste.

## 0.5.4
- **Interaktive Antworten (OpenUI)**, neue Lösung: Formica richtet das Werkzeug „OpenUI“ des OpenUI-Teams in Open WebUI ein, für alle Benutzer freigegeben. Das Modell antwortet damit bei passenden Fragen mit Diagrammen, Tabellen, Formularen, Schritten und Folgefragen; Klicks und Formulare gehen als Nachricht zurück in den Chat.
- Der Renderer (OpenUI 0.2.4, MIT) kommt mit HTTPS von diesem Server statt vom CDN, also auch ohne Internetzugriff der Benutzer. Werkzeug und Renderer werden aus festen Versionen geladen und gegen Prüfsummen geprüft.
- Wahlweise in allen Modellen eingeschaltet oder von den Benutzern im Chat zuzuschalten. Beim Deaktivieren entfernt Formica das Werkzeug wieder.
## 0.5.3
- **Eigenes Zertifikat hochladen** (neue Zugriffsart „HTTPS mit eigenem Zertifikat“): PFX/P12 mit Passwort (auch ältere Windows-Exporte) oder PEM-Zertifikat mit Kette plus Schlüssel. Formica prüft, ob Schlüssel und Zertifikat zusammenpassen und ob es für den Hostnamen und alle Subdomains gilt, und zeigt das Ablaufdatum in der Übersicht (gelb unter 30, rot unter 14 Tagen).
- Neue Einstellung **„Subdomains unter“**: Subdomains der Lösungen unter einer anderen Domäne als dem Hostnamen, z. B. ki.domain.de mit n8n.domain.de, passend zu einem Wildcard-Zertifikat *.domain.de

## 0.5.2
- **Let's Encrypt über DNS** (DNS-01) mit Hetzner (neue Cloud-API der Hetzner Console): öffentliche Zertifikate auch für Server, die aus dem Internet nicht erreichbar sind; keine offenen Ports nötig. Formica baut dafür einmalig ein eigenes Caddy-Image mit dem Hetzner-Modul.
- Prüfung des TXT-Eintrags über öffentliche Resolver, damit ein internes DNS (Split-Brain) nicht stört
- Die Datei-Ansicht blendet jetzt auch DNS-Token, Entra-Geheimnisse und Schlüssel der Lösungen aus

## 0.5.1
- **Anmeldung der Benutzer in Open WebUI mit Microsoft Entra ID** (Einstellungen → Benutzer): mit der App der Formica-Verwaltung oder einer eigenen. Konten entstehen bei der ersten Anmeldung, vorhandene mit gleicher E-Mail werden übernommen.
- Optionen: nur Microsoft-Anmeldung, Zugriff nur mit App-Rolle `user`/`admin` (`admin` wird Open-WebUI-Admin), Entra-Gruppen als Open-WebUI-Gruppen, erlaubte E-Mail-Domänen
- Formica prüft, dass Open WebUI über HTTPS erreichbar ist (Entra-Pflicht)

## 0.5.0
- **Sicherung und Wiederherstellung** (neuer Reiter „Sicherung“): alle Daten der Lösungen (Open WebUI, Wissensdatenbanken, Hermes-Profile, Hindsight, n8n, Zertifikate, eigene Lösungen) plus die Formica-Einstellungen mit allen Schlüsseln und Konten. Modelle und Caches werden ausgelassen.
- Konsistent: die Dienste werden für die Sicherung kurz angehalten
- Zeitplan (täglich zur eingestellten Uhrzeit), Aufbewahrung hier und am Ziel, Sicherung vor jedem Formica-Update
- Verschlüsselung mit AES-256 (Passwort), Prüfung des Passworts vor dem Wiederherstellen
- Kopie nach SMB (Windows-Freigabe, NAS), SFTP, S3 oder WebDAV über rclone, mit „Ziel testen“
- Wiederherstellen einzelner Bereiche oder alles, auch auf einem neuen Server (mit Einstellungen und Konten); ausgepackt wird neben den alten Daten, ersetzt wird erst bei vollständigem Archiv
- Übersicht zeigt die letzte Sicherung

## 0.4.6
- **Mehrere Konten** für die Formica-Verwaltung (Einstellungen → Konten), Rollen „Admin“ und „Nur lesen“. Das bisherige Passwort wird zum Konto `admin`; Anmelden ohne Benutzernamen geht weiter.
- **Anmeldung mit Microsoft Entra ID** (OpenID Connect mit PKCE): Admins werden über ihre E-Mail oder über eine Entra-Gruppe erkannt (Admin- und Nur-lesen-Gruppe). Ein Admin mit Passwort bleibt als Notzugang.
- Formica-Verwaltung optional über Caddy mit HTTPS (eigener Port oder Subdomain), damit Entra ID eine https-Adresse bekommt
- Anmeldungen, Konto-Änderungen und abgelehnte Entra-Anmeldungen stehen in den Ereignissen
- `formica reset-password` entfernt die Passwörter der Admins und öffnet die Einrichtung neu; Entra-Konten bleiben

## 0.4.5
- Neue Lösung **Hindsight (Gedächtnis)**: Formica stellt Hindsight (Vectorize) mit eigener PostgreSQL/pgvector bereit oder verbindet einen vorhandenen Hindsight. Sprachmodell von MyrmidLM, Embeddings von Formica, API mit Schlüssel, Oberfläche mit Zugangsschlüssel (Port 9999 oder Subdomain).
- Hermes nutzt Hindsight automatisch als Gedächtnis: Formica installiert das Hindsight-Plugin, und jedes Hermes-Profil (also jeder Benutzer) bekommt seine eigene Bank `hermes-<profil>`. Ausschalten nimmt die Einstellung wieder zurück.

## 0.4.4
- Hermes: jedes Benutzerprofil bekommt sein eigenes HOME für Werkzeuge (`terminal.home_mode: profile`), damit Git-, SSH- und CLI-Anmeldungen nicht zwischen Benutzern geteilt werden
- Hermes: nutzt das Standardprofil Hindsight als Gedächtnis, bekommt jedes Benutzerprofil eine eigene Bank (laut Hermes-Doku teilt ein Klon sonst die Bank des Originals)

## 0.4.3
- Neue Lösung **Hermes Agent**: Formica stellt Hermes (offizielles Docker-Image) bereit oder verbindet einen vorhandenen Hermes. Im Chat erscheint er als eigenes Modell („Hermes“), das Modell dahinter kommt von MyrmidLM.
- Ein Hermes-Profil je Benutzer: Die neue Hermes-Bridge erkennt den Benutzer an einer signierten Kennung von Open WebUI (JWT) und legt beim ersten Chat sein Profil an: eigenes Gedächtnis, eigene Skills und Sitzungen, eigener Schlüssel. Hermes bedient alle Profile aus einem Gateway (`/p/<profil>/v1`).
- Terminal, Code-Ausführung und Dateizugriff nur für Admins (einstellbar), weil Hermes-Profile kein Dateisystem trennen
- Nebenaufgaben von Open WebUI (Titel, Tags, Suchanfragen) gehen am Agenten vorbei direkt an MyrmidLM
- Websuche des Agenten über das SearXNG von Formica, wenn die Websuche aktiv ist
- Liste „Benutzerprofile anzeigen“ in der Lösung Hermes Agent

## 0.4.2
- Bilder über MyrmidLM (ab 2.16.0) mit beiden Engines: stable-diffusion.cpp oder ComfyUI auf dem MyrmidLM-Host, Modelle wie Z-Image Turbo, FLUX.1 schnell und Qwen-Image
- Neue Wahl „ComfyUI mit Workflow“: Open WebUI nutzt seine ComfyUI-Anbindung über den Master (`/comfy`), mit dem Standard-Workflow des Modells von MyrmidLM oder einem eigenen Workflow samt Knoten-Zuordnung
- Beim Speichern fragt Formica MyrmidLM nach Modell, Engine und Standardgröße und zeigt sie an
- Neue Installationen nutzen für Bilder standardmäßig das Modell-Backend

## 0.4.1
- Bilder erzeugen „über das Modell-Backend (MyrmidLM)“: das Bildmodell läuft auf einem MyrmidLM-Host (CPU oder eigene GPU, ab MyrmidLM 2.15.0), Open WebUI nutzt `/v1/images/generations` des Masters mit dessen Key. Formica startet dann keinen eigenen Bild-Container.

## 0.4.0
- Neue Lösung „Dateien erzeugen“: Open WebUI erstellt Excel (.xlsx), Word (.docx), PDF und CSV direkt aus dem Chat und gibt einen Download-Link zurück. Zahlen werden als Zahlen übernommen, auch im deutschen Format (11,25); Dateien werden nach einstellbarer Zeit gelöscht. Wird automatisch als Werkzeug in Open WebUI eingetragen.
- Neue Lösung „Bilder erzeugen“: Stable Diffusion über stable-diffusion.cpp (sd-server) auf der CPU oder einer NVIDIA-GPU, Modell wählbar (SD 1.5, SD Turbo, SDXL Turbo, wird einmalig geladen), oder ein externer OpenAI-kompatibler Bilddienst
- Docker-Images aus dem Formica-Repo werden beim Übernehmen gebaut

## 0.3.1
- „Von Formica gesetzt“ zeigt jetzt Name und Wert jeder Variable; Passwörter und Keys verdeckt mit „anzeigen“, lange Werte gekürzt mit „ganz anzeigen“
- Knopf „Anpassen“ übernimmt eine Variable mit ihrem Wert als eigenen Eintrag; überschriebene Werte sind durchgestrichen

## 0.3.0
- Neue Startseite „Cockpit“ wie im meloki AdminPACK: Lösungskarten mit Status, Updates, Monitoring (CPU, RAM, GPU, Speicher, GPU-Verlauf der letzten 5 Minuten, Ereignisse), Sicherheit, Backup, Modell-Backend, System
- Neuer Reiter „Lösungen“: Lösungen und Verbünde aktivieren und deaktivieren, starten, stoppen, neu starten
- Neue Lösungen: Websuche (SearXNG, direkt in Open WebUI eingebunden), Whisper (Spracheingabe, Modell wählbar), n8n
- Eigene Lösungen: beliebiger Container mit Image, Port, Umgebungsvariablen, Volumes und optional GPU
- Erreichbar über eigenen Port oder Subdomain, mit HTTPS je nach Betriebsart
- Ereignisprotokoll (Anmeldungen, Änderungen, Vorgänge), im Reiter Logs durchsuchbar; Suche auch in den Logs der Dienste

## 0.2.3
- Einstellungen → „Erweitert: eigene Umgebungsvariablen“ je Dienst (Open WebUI, Docling, Qdrant, Embeddings, PostgreSQL, Caddy), wie bei meloki
- Markiert, wenn ein Eintrag einen Wert von Formica überschreibt; Warnung bei Variablen, die die Dienste miteinander verbinden
- Liste der Variablen, die Formica selbst setzt

## 0.2.2
- Adressen dürfen jetzt auch mit dem vollen Pfad eingetragen werden (…/v1/embeddings, …/v1/chat/completions): Formica nimmt die Basisadresse

## 0.2.1
- Embeddings wählbar: auf diesem Server, über das Modell-Backend (MyrmidLM ab 2.14.0, GPU oder CPU im Cluster) oder eigene Adresse
- Knopf „Embeddings testen“ zeigt Dimensionen und Antwortzeit
- Läuft das Embedding-Modell nicht mehr hier, startet Formica den Container dafür nicht mehr

## 0.2.0
- Neuer Reiter „Monitor“ wie bei MyrmidLM: CPU mit Kernen und Temperatur, RAM, Datenträger- und Netzwerkdurchsatz mit Verlauf
- Auslastung jedes Dienstes (CPU, RAM, Netz, Platte, Prozesse)
- Modell-Cluster aus dem MyrmidLM-Dashboard: Tempo, GPU-Auslastung, VRAM, Temperatur, Leistung, PCIe, Kontext-Füllung, Cache und letzte Anfragen
- Die Verwaltung läuft jetzt im Host-Netz (echte Netzwerkwerte); ältere Installationen werden einmalig automatisch umgestellt

## 0.1.3
- Neue Karte „Chat und Tempo“: eigenes Modell für Nebenaufgaben (z. B. fast), Suchanfragen, Titel, Tags, Folgefragen und Autovervollständigung einzeln schaltbar
- Standard schneller: keine eigenen Suchanfragen, keine Tags, keine Autovervollständigung

## 0.1.2
- Updates direkt in der Oberfläche: prüfen und mit einem Klick installieren, mit Rückfall auf die vorige Version
- CPU-Auslastung in Prozent mit Balken statt Load-Werten
- Design wie MyrmidLM, mit Umschalter automatisch, dunkel und hell

## 0.1.1
- Texterkennung (OCR) für Docling einstellbar: automatisch, erzwingen, aus
- Tabellen werden immer genau erkannt
- Update-Hinweis von Open WebUI ausgeblendet, Updates kommen über Formica

## 0.1.0
- Erste Version: Installation, Verwaltungsoberfläche, Open WebUI, PostgreSQL, Qdrant, Docling, Embeddings, Caddy
