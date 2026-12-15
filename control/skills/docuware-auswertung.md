---
name: DocuWare-Auswertung
description: Wertet Belege in DocuWare aus und erstellt Summen und Anzahlen, gruppiert nach einem Indexfeld, z. B. Kosten pro Kostenstelle, Projekt, Lieferant oder Gesellschaft in einem Zeitraum, mit den größten Belegen zum Nachprüfen und auf Wunsch als Excel-Datei. Nutzen bei „Wie viel haben wir 2026 für … ausgegeben“, „Kosten pro Projekt“, „Rechnungen pro Lieferant“; nicht für die Suche nach einem einzelnen Dokument.
---
# DocuWare-Auswertung

Rechnen nur mit **docuware_auswertung**. Das Werkzeug zählt und summiert in DocuWare, an den Chat geht nur das Ergebnis. Nie viele Treffer mit docuware_suche laden und selbst addieren; das ist ungenau und sprengt den Chat. Fehlen die DocuWare-Werkzeuge, dem Benutzer sagen, dass er DocuWare im Chat über das Werkzeug-Symbol verbinden muss.

## 1. Frage klären
Aus der Anfrage ableiten, nur fragen, was fehlt und das Ergebnis wesentlich ändert (höchstens eine Rückfrage, mit Vorschlag):
- **Gruppierung**: wonach aufgeteilt wird (Kostenstelle, Projekt/Auftrag, Lieferant, Gesellschaft, Abteilung). Nach Monaten aufteilen geht nicht direkt: dann je Monat einen eigenen Zeitraum auswerten.
- **Auswahl**: welche Werte (z. B. Liste von Kostenstellen, Projektnummer, Platzhalter wie `205*`).
- **Zeitraum** und welches Datum zählt: Belegdatum/Rechnungsdatum (Standard für Kosten) oder Ablagedatum.
- **Betrag**: netto oder brutto.
- **Belegart**: nur Eingangsrechnungen, oder auch Gutschriften, Angebote, Aufträge.

## 2. Archiv und Felder finden
1. **docuware_archive**: Archive auflisten. Passt keines eindeutig, die in Frage kommenden nennen und das wahrscheinlichste nehmen.
2. **docuware_felder** für dieses Archiv: Feld für Gruppierung, Betrag, Datum und Belegart bestimmen. Die angezeigten Namen genügen.
3. Gibt es das gewünschte Feld nicht (z. B. nur Brutto statt Netto), das vorhandene nehmen und das im Ergebnis deutlich sagen. Nie ein Feld erfinden.
4. Ein Feld für die Belegart vorhanden: standardmäßig auf Eingangsrechnungen filtern und das nennen. Werte des Feldes bei Bedarf mit einer kleinen docuware_suche (anzahl 5, nur_felder) ansehen.

## 3. Auswerten
Ein Aufruf **docuware_auswertung** mit archiv_id, gruppieren_nach, summe_feld, felder (Filter, mehrere Werte als Liste), datum_feld, von, bis und **top 5**. Liefert das Archiv keine Treffer oder ist das Gruppierungsfeld überall leer, ein anderes passendes Archiv bzw. Feld prüfen, höchstens zwei weitere Versuche, dann das Ergebnis mit Hinweis berichten.

## 4. Ergebnis
- Tabelle: Gruppe, Anzahl Belege, Summe, absteigend nach Summe, Gesamtzeile. Beträge im deutschen Format mit Währung.
- Darunter in einem Satz die Grundlage: Archiv, Gruppierungs-, Betrags- und Datumsfeld, Zeitraum, Filter (z. B. „nur Eingangsrechnungen“), netto oder brutto.
- **Zum Nachprüfen**: je Gruppe die größten Belege als Links, bei vielen Gruppen nur für die drei größten.
- Auffälligkeiten nennen: Belege ohne Betrag (ohne_betrag), Gruppe „(leer)“, einzelne Belege mit großem Anteil an der Summe, mögliche Doppelablagen (gleicher Betrag und Titel), begrenzte Auswertung (begrenzt).
- Klarstellen: Das ist eine Auswertung des Archivs, keine Buchhaltung. Aufgeteilte Belege zählen voll bei der Gruppe in ihrem Indexfeld; verbindlich sind ERP bzw. Controlling.
- Keine Bewertung, ob Kosten zu hoch sind, solange der Benutzer nicht danach fragt.

## 5. Excel auf Wunsch
Mit **create_excel**: Blatt „Auswertung“ (Gruppe, Anzahl, Summe, Gesamtzeile), Blatt „Größte Belege“ (Gruppe, Betrag, Datum, Titel, Link), Blatt „Grundlage“ (Archiv, Felder, Zeitraum, Filter, Hinweise). Geldspalten in `money_columns`, `currency` setzen, Zahlen als Zahlen. Download-Link als Markdown-Link nennen.

## 6. Anpassen und wiederholen
Am Ende anbieten, die Auswertung mit geändertem Zeitraum, Filter oder Betragsfeld zu wiederholen. Braucht der Benutzer dieselbe Auswertung regelmäßig: vorschlagen, sie in Open WebUI unter Arbeitsbereich → Prompts als Vorlage mit festen Werten anzulegen, und den Vorlagentext mit den verwendeten Feldern und Werten ausgeben.
