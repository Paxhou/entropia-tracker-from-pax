# Entropia Tracker from Pax

Ein kostenloser Tracker für **Entropia Universe** (Hunting, Mining, Fishing, Swunten, Crafting).
A free tracker for **Entropia Universe** (hunting, mining, fishing, sweating, crafting).

> Kein offizielles Tool von MindArk. Liest nur dein `chat.log` und deinen Bildschirm – kein Zugriff auf den Spielspeicher.
> Not an official MindArk tool. Only reads your `chat.log` and your screen – no access to game memory.

## Funktionen / Features
- Sessions laufen automatisch im Hintergrund mit, Abschnitte für Teil-Auswertungen
- Kosten, Loot, Return in TT und mit Markup getrennt, Lifetime-Return-Graph
- Loadouts mit Nexus-Daten, automatische Waffen-/Werkzeug-Erkennung
- Mining: Karte, Funde, Routenplanung, Markup-Check
- Fishing: Fischdatenbank mit Ingame-Uhrzeit
- Mob-Datenbank: Drops, Drop-Chancen, Skills je Mob
- Inventar mit Konto-Import, Reitern, Suche, Wertverlauf
- Sprache: Deutsch / English

## Download
**Einfach:** Unter **Releases** (rechts) die Datei `Entropia Tracker from Pax.exe` herunterladen und starten.
**Easy:** Download `Entropia Tracker from Pax.exe` from **Releases** (right side) and run it.

Windows kann beim ersten Start warnen („Computer wurde geschützt“) → „Weitere Informationen“ → „Trotzdem ausführen“.
Windows may warn on first start → "More info" → "Run anyway".

**Mit Python:** `entropia_tracker.py` und `start_tracker.bat` in einen Ordner legen, `start_tracker.bat` doppelklicken (Python 3.11+ nötig).

## Erste Schritte / First steps
1. Im Spiel Chat-Logging aktivieren (Optionen → Chat-Log speichern).
2. Tracker starten, Sprache wählen, unter Einstellungen den Avatar-Namen eintragen.
3. Losspielen – der Tracker startet beim ersten Schuss / Drop / Fang automatisch.

## Selbst bauen / Build the .exe
`build_exe.bat` doppelklicken → die .exe liegt danach im Ordner `Weitergeben`.
