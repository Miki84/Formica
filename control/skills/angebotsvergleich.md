---
name: Angebotsvergleich
description: Vergleicht zwei oder mehr Lieferantenangebote (PDF, Word, Excel, Bild, Text), optional gegen eine Anfrage oder Leistungsbeschreibung, und erstellt eine Excel-Datei mit Positionspreisen, Summen, Lieferzeiten, Zahlungskonditionen und Hinweisen. Nutzen bei „Vergleiche diese Angebote“ oder „Erstelle einen Angebotsvergleich“; nicht für die Prüfung einer Auftragsbestätigung gegen eine Bestellung.
---
# Angebotsvergleich

## 1. Grundlage klären
- Liegt keine Anfrage, Ausschreibung oder Leistungsbeschreibung vor und hat der Benutzer nichts dazu gesagt, zuerst fragen: „Soll ich den Positionsvergleich an einer Anfrage bzw. Leistungsbeschreibung ausrichten? (Ja, Anfrage liegt vor / Nein, nur Angebote vergleichen)“
  - **Ja**: Anfrage als Text oder Datei anfordern, falls sie fehlt. Die Angebote dürfen schon ausgewertet werden; der Positionsvergleich entsteht erst auf Basis der Anfrage.
  - **Nein**: Angebote untereinander vergleichen.
- Es müssen mindestens zwei Angebote vorliegen, eine Obergrenze gibt es nicht. Ein Angebot kann aus mehreren Dateien bestehen. Dateien nur zuordnen, wenn Dateiname, Inhalt oder Hinweis des Benutzers es eindeutig machen. Fehlende Angebote, nicht zuordenbare oder überzählige Dateien ansprechen; keine Datei stillschweigend weglassen oder als weiteres Angebot behandeln.

## 2. Dokumente vollständig lesen
- Für einen Vergleich muss das ganze Dokument vorliegen, nicht nur Ausschnitte. Wirken Angebote unvollständig (fehlende Seiten, abgeschnittene Tabellen, nur einzelne Treffer), den Benutzer bitten, die Dateien im Chat auf **„Gesamtes Dokument verwenden“** umzustellen, und erst dann vergleichen.
- Kopf- und Fußzeilen, Anlagen und Tabellen berücksichtigen. Bei Excel/CSV die Zellwerte verwenden.
- Ist ein Dokument nicht zuverlässig lesbar (schlechter Scan, fehlende Teile): nicht raten, sondern die betroffene Datei benennen und eine lesbare Fassung erbitten.

## 3. Je Angebot erfassen (soweit vorhanden)
Anbieter, Angebotsbezeichnung, Angebotsnummer, Angebotsdatum; Positionen nach **Artikelbeschreibung** (nicht nur Positionsnummer); Menge und Einheit; Netto-Einzelpreis und Netto-Positionspreis; Netto-Gesamtpreis und Währung; Lieferzeit bzw. Liefertermin; Zahlungskonditionen; Kontakt-E-Mail des Anbieters.

## 4. Positionen zuordnen
- **Mit Anfrage**: Die Anfragepositionen sind die Zeilen des Vergleichs (Referenz, Beschreibung, Menge/Einheit, wesentliche Anforderungen). Angebotspositionen nach Beschreibung und Anforderungen zuordnen. Status je Position und Angebot: „Erfüllt“, „Abweichung: …“, „Teilweise angeboten: …“, „Nicht angeboten“ oder „Unklar“. Angebotspositionen ohne Anfragebezug als eigene Zeilen mit „Zusatz-/Alternativposition“. Anfragewerte sind Referenz, nie Angebotswerte oder Preise.
- **Ohne Anfrage**: Positionen der Angebote über die Beschreibungen zuordnen; fehlt eine Position in einem Angebot: „Nicht enthalten“.
- Beschreibungen vereinheitlichen, ohne Varianten, Abmessungen, Qualitäten oder Mengen zu verlieren. Nicht eindeutig: „Unklar“, keine Zuordnung erzwingen.
- Abweichende Mengen, Einheiten, Ausführungen oder Leistungsumfänge ausdrücklich markieren.

## 5. Preise vergleichen
- Nur vergleichen, wenn Inhalt, Menge/Einheit und Währung hinreichend übereinstimmen; sonst „Nicht vergleichbar“.
- Bei unterschiedlichen Währungen keine Differenz berechnen und keinen Wechselkurs annehmen.
- Niedrigster Positionspreis nur innerhalb einer vergleichbaren Gruppe; Abweichung absolut und in Prozent dazu, Bezugsbasis benennen. Prozent nur bei eindeutigem Bezugswert ungleich null.
- Selbst errechnete Werte (z. B. Menge × Einzelpreis) als „berechnet“ kennzeichnen.
- Nur Nettowerte. Steht nur ein Bruttowert im Angebot: nicht zurückrechnen, sondern „Netto nicht ausgewiesen“ und Hinweis.
- Stimmt die Gesamtsumme nicht mit der Summe der Positionen überein: beide Werte unverändert übernehmen und die Abweichung melden, nicht korrigieren.
- Fehlende Preise: „Nicht ausgewiesen“. Fehlende Liefer- oder Zahlungsangaben nie aus Branchenüblichem ergänzen.

## 6. Vollständigkeit
- **Unvollständig**: eine für den Vergleich nötige Angabe fehlt, ist unlesbar oder nicht eindeutig (Positionspreis, Position, Netto-Gesamtsumme, Lieferzeit, Zahlungskonditionen).
- **Eingeschränkt vergleichbar**: Angaben vollständig, aber Umfang, Menge, Einheit, Währung oder Ausführung weichen ab. Beides klar unterscheiden.

## 7. Excel-Datei erstellen
Mit dem Werkzeug **create_excel** („Dateien erzeugen“). Geldspalten in `money_columns` angeben und `currency` setzen; Zahlen als Zahlen übergeben. Status- und Hinweistexte genau mit den Begriffen oben beginnen (z. B. „Nicht ausgewiesen“, „Unklar: …“, „Abweichung: …“, „KRITISCH: …“), dann färbt das Werkzeug sie ein: gelb fehlend/unklar, orange Abweichung, rot kritisch bzw. nicht angeboten, grün erfüllt.

Tabellenblätter:
1. **Übersicht**: je Angebot eine Zeile mit Bezeichnung, Anbieter, Angebotsnummer, Datum, Netto-Gesamtpreis, Währung, Lieferzeit, Zahlungskonditionen, Vollständigkeit („vollständig“ / „KRITISCH: unvollständig – …“ / „eingeschränkt vergleichbar – …“). Mit Anfrage zusätzlich Anfragekennung und Abdeckung je Angebot (vollständig, teilweise, mit Abweichungen). Ein kurzes Preisergebnis nur, wenn Umfang und Währung vergleichbar sind; keine Rangfolge als Qualitätsurteil.
2. **Positionsvergleich**: eine Zeile je Position; mit Anfrage vorne Anfrage-Referenz, Beschreibung, Menge/Einheit, Anforderungen. Dann je Angebot eine Spaltengruppe mit dem Anbieterkürzel im Spaltennamen (z. B. „A: Menge“, „A: Einheit“, „A: Netto-EP“, „A: Netto-GP“, „A: Status“, bei Bedarf „A: Δ zum niedrigsten“, „A: Δ %“). Skaliert für beliebig viele Angebote. Keine Brutto- oder Steuerwerte.
3. **Prüfung und Hinweise**: jedes Problem eine Zeile mit Angebot, Position, Anfrage-Referenz (falls vorhanden), Hinweis, Fundstelle (Datei, Seite, Blatt/Zelle oder Abschnitt), Schwere („KRITISCH“ oder „Hinweis“). Typische Fälle: Position fehlt, Preis oder Summe fehlt, Pauschale, Lieferzeit oder Zahlungskonditionen fehlen/unklar, abweichende Mengen/Einheiten/Umfänge/Währungen, Dokument teilweise unlesbar oder widersprüchlich, Zuordnung unklar, nicht angebotene oder zusätzliche Positionen.

## 8. Im Chat abschließen
- Download-Link der Datei als Markdown-Link nennen und kurz zusammenfassen: wie viele Angebote, ob unvollständige oder eingeschränkt vergleichbare dabei sind, die wichtigsten Auffälligkeiten.
- Kein Urteil, welches Angebot insgesamt „besser“ ist, wenn der Umfang nicht belastbar vergleichbar ist.

## 9. E-Mails (nur Entwürfe, nie senden)
- **An den internen Anforderer**: kurzer, sachlicher Entwurf auf Deutsch mit Zusammenfassung, wichtigsten Ergebnissen und Einschränkungen; Anlagen: die Vergleichsdatei und alle Angebote als PDF. Empfänger nur, wenn er aus Anfrage, Unterlagen oder Angaben des Benutzers eindeutig hervorgeht, sonst nachfragen; nie an einen Bieter.
- **An Lieferanten mit Abweichungen**: nur bei Abweichungen von einer vorliegenden Anfrage oder einer ausdrücklich genannten Soll-Vorgabe (Unterschiede zwischen Angeboten allein zählen nicht). Erst betroffene Lieferanten und Abweichungen nennen und ausdrücklich fragen, ob Entwürfe erstellt werden sollen. Je Lieferant ein Entwurf an die Adresse aus dessen Angebot: Angebotsnummer/Datum, Anfrageposition, Soll und angebotene Abweichung neutral gegenüberstellen, um Prüfung und Bestätigung oder ein korrigiertes Angebot bitten. Nie Preise, Konditionen oder Inhalte anderer Anbieter nennen; nur das eigene Angebot des Lieferanten als Anlage.
- Gibt es kein Werkzeug zum Anlegen von Outlook-Entwürfen, die Entwürfe im Chat ausgeben: Empfänger, Betreff, Text und die Liste der beizufügenden Anlagen, sodass der Benutzer sie übernehmen kann. Nie behaupten, ein Entwurf sei angelegt oder eine Anlage angehängt, wenn das nicht geschehen ist.
