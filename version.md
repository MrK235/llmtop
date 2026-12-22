# Versionsgeschichte — llmtop

## Schema

`VERSION = "X.Y.Z"` in `llmtop.py` ist die maßgebliche Versionsquelle. Bei einem
Release werden diese Datei, `README.md` und `status.md` auf denselben Stand
gebracht.

- **Patch** (`X.Y.Z+1`): Standard für Fehlerkorrekturen und kleine Erweiterungen,
  auch für kleine Anzeige- oder Bedienverbesserungen.
- **Minor** (`X.Y+1.0`): nur auf ausdrücklichen Wunsch für einen größeren,
  abwärtskompatiblen Funktionsstand.
- **Major**: nur auf ausdrücklichen Wunsch für inkompatible Bedien- oder
  Schnittstellenänderungen.

Reine Dokumentationskorrekturen ändern die Version nicht.

## Changelog

### 2.6.0 — 22.12.2026

Zusammenfassung der Versionen 2.5.38 bis 2.5.45 als Release; gegenüber 2.5.45 ohne Programmänderung.

- Ressourcen: Eine schlafende NVIDIA-Karte wird nicht mehr geweckt, System-Snapshots werden angehängt statt ständig neu geschrieben.
- Messwerte: Prefill und TTFT ohne Prompt-Cache, Zeitüberschreitungen zählen 0 Punkte, korrekter GPU-Anteil und VRAM, Warnung bei CPU-Betrieb. Benchmark-Ergebnisse sind mit Sitzungen vor 2.5.40 nur eingeschränkt vergleichbar.
- Sicherheit und Datenerhalt: begrenzte `.env`-Schlüssel, gespeicherte Keys nur an ihre Adresse, Rejudge und History-Löschen ohne Datenverlust.
- Bedienung: Abbruch wirkt sofort, Live-Werte während des Laufs, überarbeitete Weboberfläche (Filter, Handy, Barrierefreiheit) und TUI (`q`/`Esc` schließen erst Fenster, mehr Werte bei 80×24).
- Adapter und Gateway: Open WebUI ohne Bremse durch den Collector, Hermes ohne verlorene Abschlüsse, Pi mit allen Modellschritten, Strata-Gateway rund 0,7 s schneller je Anfrage.

### 2.5.45 — 22.12.2026

- Tests: Der Test der TUI-Hauptschleife wartet auf das Ende der Erfassungsthreads und schreibt keine Messzeile mehr in die echte `history.jsonl`.

### 2.5.44 — 22.12.2026

- Tests: unabhängig von einem laufenden Strata und von der Reihenfolge der Testfälle.
- Bericht `plan/2026-12-22_code-und-ux-review-v2.5.37.md` um den Umsetzungsstand ergänzt.

### 2.5.43 — 22.12.2026

- Fenster: `q` und `Esc` schließen zuerst Details oder Hilfe, erst danach beendet `q` das Programm (Haupt-TUI und Benchmark). Der Fenstertitel nennt `Esc`; `Pos1`/`Ende` springen in Details an Anfang und Ende.
- 80×24: Tok/s sowie Datum und Uhrzeit sind sichtbar, die zweite GPU hat eine eigene Zeile, geladene Modelle stehen mit Namen da und Strata-Modelle zählen mit. Bei wenig Platz entfällt der Kontextbalken vor Tok/s und Dauer.
- Status ohne Farbe erkennbar: `●` läuft, `○` nicht eingerichtet, `✗` Fehler. Der Balken eines Modells zeigt VRAM als `#` und RAM als `·`; Strata erscheint nicht mehr in Warnfarbe.
- Modellkarte: Lange Strata-Angaben laufen nicht mehr ineinander. Ein Strata-Modell heißt überall gleich (Preset-Kennung), auch in neuen Benchmark-Runs.
- Breite Zeichen (z. B. Chinesisch) sprengen Rahmen und Spalten nicht mehr.
- History löschen legt vorher `runs.jsonl.bak` an und nennt die Anzahl; ohne Sicherung wird nichts gelöscht.
- Texte durchgehend deutsch (Fußzeile, „entlädt in“); `--bench-preset` nennt auch `schwer`.

### 2.5.42 — 22.12.2026

- Runs: Der Modellfilter berechnet Gruppen aus den passenden Runs neu (Modell, Anzahl, Dauer, Energie, Tokens); bisher zeigte er die Werte der ganzen Gruppe. Bei Fensterbreiten bis 1600 Pixel passt die Tabelle ohne Querscrollen.
- Monitor: „Aktueller Run“ folgt dem laufenden Run, eine eigene Auswahl bleibt stehen. Der Bereich heißt „Geladene Modelle“ und zeigt Ollama und Strata; die gewollte Aufteilung von Strata erscheint nicht mehr rot. Unplausible oder am Prozess gemessene Ollama-Größen sind gekennzeichnet. Während die Grafikkarte schläft, zeigt der VRAM-Verlauf nicht ersatzweise die iGPU.
- Benchmark: Modellliste mit einzeiligen Zeilen und der VRAM-Einschätzung direkt hinter dem Namen; Kategorien ohne Aufgabe im Profil sind ausgegraut; der Hinweis zum Langkontext nennt den tatsächlich genutzten Kontext; Teilergebnisse tragen ein `*`; Hinweis, wenn die erste Antwort im Kaltstart ungewöhnlich lange dauert.
- Ollama: „Laden“ in der Liste nutzt die Verweildauer des Servers statt „dauerhaft“; der Knopf bleibt bis zum Ende gesperrt.
- Handy: kein seitliches Überlaufen mehr, die Sitzungsliste ist beim Anlegen eines Laufs eingeklappt, Bedienelemente sind mindestens 32 Pixel hoch.
- Barrierefreiheit: Meldungen für Screenreader (`aria-live`), Sortierrichtung (`aria-sort`) in allen Tabellen, modales Detailfenster mit Knopf „Schließen“, mehr Kontrast für Orange im hellen Modus. „unload in“ heißt „entlädt in“.

### 2.5.41 — 22.12.2026

- Abbruch und Zeitlimit wirken sofort, auch während ein Modell lädt oder einen langen Prompt verarbeitet (bisher erst mit dem nächsten Datenpaket, im Test nach über 60 s noch nicht). Das gilt auch für Ollama-Judges.
- `--chat`, `--generate` und Benchmark melden jede Sekunde einen Live-Stand: Ausgabe und Tok/s sind bis zum Ende geschätzt (`~`), lange Runs verschwinden nicht mehr nach 90 s aus „Aktuelle Runs“. Strg-C beendet einen Run sauber (Status abgebrochen, Exit 130) statt mit Traceback.
- Open-WebUI-Adapter: Ereignisse gehen im Hintergrund an den Collector; ein hängender Collector bremst die Antwort nicht mehr, Abschlüsse werden bis zu dreimal versucht. Kompaktierungen im laufenden Stream zählen einfach statt doppelt. Der Speicher je Chat ist begrenzt.
- Hermes-Plugin: Beim Prozessende werden offene Ereignisse noch übertragen (höchstens 1 s); lange Anfragen senden alle 30 s ein Lebenszeichen; Merklisten sind begrenzt. Nach dem Update einmal `--install-hermes-adapter` ausführen.
- Pi-Adapter: meldet die Ausgabe aller Modellschritte (`agent_output_tokens`); J je 1000 Token bezieht sich damit auf den ganzen Lauf statt nur auf die letzte Antwort.
- Strata-Gateway: Für ein bestätigt laufendes Modell entfallen die CLI-Aufrufe je Anfrage; bei neuem Key oder gewechseltem Modell wird einmal mit frischen Angaben wiederholt und jeder Fehler beantwortet. Ein beendetes Strata-Modell verschwindet sofort aus der Anzeige.
- Weboberfläche: Downloads, „Alle aktualisieren“ und neue Varianten sind während eines Benchmarks gesperrt, umgekehrt startet kein Benchmark während eines Downloads. `--web-open` prüft, ob auf dem belegten Port wirklich llmtop läuft. Laden ohne Angabe nutzt die Verweildauer des Ollama-Servers.
- Code-Aufgaben des Benchmarks laufen ohne Netzwerkzugriff, wo das System es erlaubt.

### 2.5.40 — 22.12.2026

- Benchmark, Prompt-Cache: Prefill und TTFT werden nur noch aus Messungen ohne Cache-Treffer gebildet (`prompt_eval_cached_count` von Ollama, `cached_tokens` von Strata; sonst nur die erste Wiederholung). Strata-Anfragen beginnen mit einer zufälligen Kennung, weil Strata Prompts über Sitzungen hinweg behält. Gespeicherte Sitzungen werden beim Lesen korrigiert. Bisher zeigte Strata bei Wiederholungen rund 20 statt 450 Tok/s, Ollama bis zum 16-Fachen zu viel.
- Benchmark, Wertung: Aufgaben im Zeitlimit zählen 0 Punkte statt `n/a`; unvollständige Modelle sind gekennzeichnet und nicht mehr „bestes Modell“; die Rauschgrenze einer Einzelmessung richtet sich nach der Aufgabenzahl (quick rund 11 statt 2 Punkte); ein interner Fehler speichert den Status „fehlgeschlagen“ statt „abgeschlossen“.
- Benchmark, Umgebung: VRAM-Spitze, GPU-Last, Temperatur und Leerlaufwarnung zählen nicht mehr die iGPU neben einer eigenen Karte; Warnung, wenn ein passendes Modell auf der CPU läuft; vorher geladene Ollama-Modelle werden danach wieder geladen; „passt in VRAM“ rechnet ohne iGPU und nennt den Kontext (8k). Scheitert der Aufbau eines Webbenchmarks, blockiert er den nächsten Start nicht mehr.
- Ollama-Speicher: Unplausibel kleine Größen aus `/api/ps` (Ollama 0.40) werden durch die Messung am Modellprozess ersetzt, ohne Messung steht `n/a`.
- Strata-Runs enthalten die vollen Prompt-Tokens (Cache-Anteil getrennt als `prompt_cached_tokens`) und das Kontextlimit.
- `OLLAMA_HOST` ohne Schema nutzt wie Ollama Port 11434; `0.0.0.0` wird als `127.0.0.1` angesprochen.
- Sensoren: AMD-APU wird am Sensor `vddnb` erkannt statt an Position 1, auch mit `--no-nvidia`; die Leistung einer AMD-Steckkarte zählt nicht mehr als CPU-Leistung. Ein Überlauf des RAPL-Zählers ergibt nicht mehr 0 J.
- `--once` zeigt laufende Strata-Modelle und Ortszeit statt UTC.

### 2.5.39 — 22.12.2026

- NVIDIA-Stromsparmodus: llmtop liest den Zustand der Karte aus sysfs und ruft `nvidia-smi` für eine schlafende Karte nicht mehr auf (Anzeige „schläft“ in TUI, `--once` und Weboberfläche). Bei einer untätigen Karte pausiert die Abfrage kurz, damit sie einschlafen kann. Bisher hielt eine offene TUI oder Weboberfläche die Karte dauerhaft wach (gemessen rund 4 W auf einem Notebook mit RTX 5070). Der Benchmark misst weiterhin durchgehend.
- System-Snapshots (`history.jsonl`): Die TUI hängt höchstens einmal pro Minute eine Zeile an, statt alle 5 s die ganze Datei neu zu schreiben (bisher hochgerechnet rund 9 GB pro Tag). Gekürzt wird erst bei der doppelten Grenze; Schreiben läuft unter der gemeinsamen Dateisperre.
- Kontextlimit-Nachtrag: ein einziger Schreibvorgang statt einem je Run, und nur noch für laufende oder in den letzten 10 Minuten beendete Runs. Alte Runs erhalten nicht mehr das heutige Limit.

### 2.5.38 — 22.12.2026

- Sicherheit: Aus der `.env` des aktuellen Ordners werden nur noch bekannte Schlüssel übernommen. Programmpfade (`LLMTOP_STRATA_BIN`, `LLMTOP_CODEX_BIN`) gelten nur aus der Umgebung oder der eigenen `~/.config/llmtop/.env`, Datei-Variablen nur mit Endung `.jsonl`. Ein fremder Ordner kann damit kein Programm mehr starten lassen.
- Sicherheit: Der gespeicherte Open-WebUI-Admin-Key geht nur an die Adresse, für die er eingegeben wurde; ein anderswo hinterlegter Strata-Key folgt keiner nicht lokalen Adresse aus `./.env`.
- Rejudge: Ein gescheiterter, abgebrochener oder lückenhafter Lauf ersetzt vorhandene Judge-Werte nicht mehr. Wiederholt derselbe Judge, bleiben ältere Einzelwerte dort erhalten, wo die neue Bewertung fehlt. Die Judge-Warnung nennt den echten Fehler (z. B. „429 Too Many Requests“) statt „nicht versucht“.
- Robustheit: Beschädigte Zeilen und ungültiges UTF-8 in JSONL-Dateien werden übersprungen; ein Fehler in der Sensorerfassung der TUI beendet den Thread nicht mehr, sondern zeigt „Werte veraltet“.
- Collector und Weboberfläche beantworten Nicht-ASCII-Token und JSON ohne Objekt mit 401/403/400; `Infinity`, `NaN` und Riesenzahlen werden nicht gespeichert. Weboberfläche und Strata-Gateway haben Verbindungszeitlimits, abgebrochene Verbindungen schreiben nicht mehr in die TUI.

### 2.5.37 — 13.12.2026

- Debian-Paket: Anwendungsmenü-Einträge **llmtop TUI** (`llmtop` im Terminal) und **llmtop Web** (`llmtop --web --web-open` im Terminal) mit Symbol `llmtop.svg` (Terminal-Prompt mit Auslastungsbalken, SVG, `hicolor/scalable`). Die Dateien liegen unter `packaging/`.
- Neue Option `--web-open` (nur mit `--web`): öffnet die Weboberfläche im Standardbrowser. Läuft auf dem Port bereits ein Server, wird nur der Browser geöffnet und mit Exit 0 beendet, damit ein zweiter Klick auf den Starter keinen Fehler zeigt.

### 2.5.36 — 13.12.2026

- Weboberfläche: Die sortierbaren Spaltenköpfe von Runs, Benchmark-Rangliste, Modellauswahl und Ollama-Verwaltung zeigen beim Überfahren eine kurze Erklärung des Messwerts (z. B. TTFT, Tok/s, Prefill/s, ±, Voll %, J/1k, Q/Wh, GPU %). Ein Test stellt sicher, dass jede Spalte einen Hilfetext hat.

### 2.5.35 — 13.12.2026

- Run-History: Grenze von 500 auf 2000 abgeschlossene Runs erhöht (`DEFAULT_RUN_HISTORY_LIMIT`, Weboberfläche und TUI), weil einzelne Benchmark-Anfragen die Liste sonst nach einem Lauf verdrängen.
- Benchmark-Export: JSON enthält je Aufgabe zusätzlich `prompt` (mehrteilige Aufgaben als `[rolle] text`), `tier`, `num_predict` und Werkzeugnamen sowie den `system_prompt`; die Prompts stammen aus dem aktuellen Aufgabenkatalog und stehen nicht in `bench.jsonl`. CSV je Aufgabe (`--bench-detail`, `--bench-answers`) hat Spalten `stufe`, `num_predict` und `prompt` (bei 32 000 Zeichen gekürzt) sowie alle Aufgabenmetriken (zusätzlich Lade-, Prefill-, Decode-, Gesamtdauer, Energiebereich, RAM-Spitze).
- Laufender Benchmark: Die Warteschlange der Weboberfläche zeigt je Modell Ø TTFT, Gesamtdauer und Stromverbrauch (J bzw. Wh) und eine Summenzeile; die Bench-TUI nennt in der Zeile „Erledigt“ Dauer, Strom und TTFT je Modell (ab 84 Spalten) und insgesamt.

### 2.5.34 — 12.12.2026

- Benchmark verschärft (Suite v2, alte Sitzungen nicht mehr vergleichbar): Statt einer leichten Grund- und einer schweren Zusatzsuite gibt es einen gemeinsamen Katalog aus 30 schweren Aufgaben mit Teilpunkten; `quick` (9), `full` (19) und `hard` (30) wählen aufsteigende Stufen. Neu bzw. verschärft: Rechnen mit Fallstricken (Halt-Zählung, Salzlösung, Annuität), Logikrätsel mit drei Merkmalen, Fakten mit mehreren unbeantwortbaren Fragen, `evaluate`- und `order_tasks`-Codeaufgaben, JSON mit berechneten Feldern und relativen Daten, Anweisungen mit bis zu zehn Regeln, Langkontext mit Korrektur, Zählen und mehrstufigem Verweis, Werkzeugaufgaben mit Umrechnung, Kalendertermin und Nachfrage statt Raten.
- Neue Prüfregeln: absteigende Sortierung, maximale Eintragslänge, verschiedene Anfangsbuchstaben, verbotene Zeichen, Wortzahl und Pflichtwort je Satz, Prüfung `clarify` (Nachfrage statt Werkzeugaufruf).
- Streuung und Aussagekraft: Zusammenfassung je Modell mit `quality_sd` (Standardabweichung über Wiederholungen), `quality_reps` und `tasks_perfect`; Spalten `±` (nur mit Wiederholungen) und `Voll%` in Text, TUI, Weboberfläche und Export; Hinweise „Nicht unterscheidbar“ bzw. „Einzelmessung“ neben „Decke erreicht“. Preset `streuung` nutzt 3 statt 5 Wiederholungen.
### 2.5.33 — 12.12.2026

- Benchmark-Export: `llmtop --bench-export ID|last [--bench-format csv|json] [--bench-detail] [--bench-answers] [--bench-out DATEI]`. JSON ist die vollständige gespeicherte Sitzung (inkl. der auf 2 000 Zeichen gekürzten Antworten); CSV hat eine Zeile je Modell (Kennzahlen, Kategorien), mit `--bench-detail` je Aufgabe, mit `--bench-answers` zusätzlich die Antwort als Spalte. Texte mit `=`, `+`, `-`, `@` am Anfang werden gegen Formelauswertung geschützt.
- Bench-TUI: Taste `e` in der Ergebnisansicht schreibt CSV (Modelle, Aufgaben, Antworten) und JSON (Modus 0600) ins Arbeitsverzeichnis. Weboberfläche: Download-Knöpfe „CSV“, „CSV Aufgaben“, „CSV Antworten“, „JSON“ im Ergebnis (`GET /api/bench/export/ID?format=&detail=&answers=`).

### 2.5.32 — 12.12.2026

- Laufende Strata-Modelle erscheinen wie geladene Ollama-Modelle unter „Geladene Modelle“ in TUI und Weboberfläche: Preset-Name, Familie, Quantisierung, Kontext, KV-Format, RAM und VRAM (neue Funktion `collect_strata()` in `llmtop_strata.py`, eigener Thread, `strata launch --status` höchstens alle 5 s). RAM/VRAM stammen aus dem Prozessbaum des Strata-Ports (`/proc`, `nvidia-smi --query-compute-apps`, ersatzweise DRM-fdinfo); ohne Messung `VRAM n/a`. Die Anzeige funktioniert auch bei nicht erreichbarem Ollama.

### 2.5.31 — 12.12.2026

- Neues Modul `llmtop_strata.py`: Strata-Erkennung (aus `llmtop_bench.py` verschoben), `StrataControl` (Presets, Start, Wechsel, Wiederherstellung) und das Gateway. `AGENTS.md`, `build_deb.sh` und README entsprechend angepasst.
- Benchmark: das Strata-Backend bietet alle gespeicherten Presets als Modelle an und startet sie nacheinander (`launch --preset NAME --restart --yes --no-tui`, Warten auf „ready“, Download-Prüfung per `--plan`, nie stilles Nachladen); nach dem Lauf wird der vorher laufende Start wiederhergestellt. Neue Ereignisse `model_loading` und `restore` (Textmodus, Weboberfläche: „Modell wird geladen“, „Strata wird zurückgestellt“); ein nicht startbares Preset scheitert einzeln mit Warnung, die übrigen laufen weiter. Weboberfläche: Strata-Modelle zeigen „läuft gerade“ oder „wird beim Lauf gestartet“.
- Gateway für Open WebUI: `llmtop --strata-gateway [--gateway-bind] [--gateway-port]`, OpenAI-kompatibel (`/v1/models`, `/v1/chat/completions`, `/v1/completions`), fester Key (`LLMTOP_GATEWAY_KEY` oder 0600-Datei), listet alle Presets, startet das angefragte bei Bedarf, sendet bei Streams Lebenszeichen während des Wechsels und nutzt den jeweils aktuellen Strata-Key.

### 2.5.30 — 12.12.2026

- Strata-Adresse und -Key werden automatisch erkannt: `strata launch --status --output json` und `strata launch --show-key --preset NAME` (Zeitlimit 5 s, 20 s Zwischenspeicher, `LLMTOP_STRATA_BIN`, PATH und übliche Orte). Ausdrücklich gesetzte Werte (`--strata-url`, `LLMTOP_STRATA_URL/KEY`, `.env`) behalten Vorrang; wird ein gesetzter Key abgelehnt, holt llmtop den aktuellen. Der Key bleibt nur im Arbeitsspeicher.
- Weboberfläche: Hinweise bei leerer Strata-Liste unterscheiden „lädt noch“, „kein Key/kein laufendes Strata“ und „nicht erreichbar oder Key abgelehnt“; `GET /api/bench/options` nennt `key_source` und `server`.
- Tests: kein echtes `strata`-CLI, keine echte `.env` (Tests laufen in einem leeren Arbeitsordner).

### 2.5.29 — 12.12.2026

- Weboberfläche: Ollama- und Strata-Modelle stehen in einer Liste und lassen sich in einem Benchmark vergleichen. Die Quelle ist ein Filter („alle Quellen“, „nur Ollama“, „nur Strata“); die Auswahl bleibt beim Filterwechsel erhalten. Strata-Modelle tragen ein Kennzeichen in Modellliste, Ergebnistabelle und Sitzungsliste; `GET /api/bench/options` liefert `backends` (Anzahl, Hinweis) und je Modell `backend` und `key` (`strata::NAME`), `POST /api/bench/start` nimmt diese Schlüssel (reine Namen bleiben Ollama).
- `BenchRunner` nimmt je Modell ein Backend (`(backend, name)` oder `backends=`); Sitzung `backend: mixed`, Modelle mit `backend`, Warnung zur gemeinsamen VRAM-Nutzung. Anfragen gehen an den Host des jeweiligen Backends (behebt, dass ein Strata-Modell sonst an Ollama ginge). Tests laufen ohne echten Strata-Server und ohne Key des Rechners.

### 2.5.28 — 12.12.2026

- Strata-Key und -Adresse werden wie die übrigen `.env`-Werte auch aus `~/.config/llmtop/.env` gelesen (`./.env` hat Vorrang), nicht mehr nur aus dem aktuellen Ordner; so findet auch eine installierte Version (`/usr/lib/llmtop`, Start aus beliebigem Ordner) den Key. Eine ältere installierte Version zeigt die Strata-Auswahl nicht: nach dem Update neu starten.

### 2.5.27 — 12.12.2026

- Strata-Backend jetzt auch in der Bench-TUI (`--bench --bench-backend strata` ohne Textmodus-Zwang; Kopfzeile „● Strata“) und in der Weboberfläche (Auswahl Ollama/Strata im Reiter „Neuer Lauf“, `GET /api/bench/options?backend=strata`, `backend` im Startauftrag).
- Judges: Mit Strata bietet die TUI nur Agent-CLIs an; die Weboberfläche listet weiterhin die Ollama-Modelle als Judges und bewertet sie über den Ollama-Host. Ein fehlender Key oder eine nicht erreichbare Strata-Adresse erscheint als Hinweis statt leerer Liste.

### 2.5.26 — 12.12.2026

- Benchmark-Backend Strata: `--bench --bench-backend strata [--strata-url URL]` führt dieselben Aufgaben und Prüfer gegen einen lokalen Strata-Server (OpenAI-kompatibel, `/v1/chat/completions`, SSE) aus. Der Key kommt aus `LLMTOP_STRATA_KEY` oder `STRATA_API_KEY` (Umgebung oder `.env`), nie aus einem Argument und nie in der Sitzung.
- `llmtop_metrics.OpenAIStream` übersetzt den SSE-Stream in die Ollama-Chunk-Form (Text, `reasoning_content` als Thinking, Tool-Calls, `usage`, llama.cpp-`timings`); Tok/s, Prefill, TTFT und Energie laufen über denselben Pfad wie bei Ollama. Ollama-Aufrufe und -Sitzungen bleiben unverändert; Strata-Sitzungen tragen `backend: strata`.
- Backend-Schicht in `llmtop_bench.py` (`OllamaBackend`, `StrataBackend`): Strata hält ein Modell je Server, daher kein Laden/Entladen, kein Kaltstart-Ladewert und kein VRAM-Anteil. Ein Ollama-Judge (`--bench-judge`) nutzt weiterhin die Ollama-Adresse.

### 2.5.25 — 06.12.2026

- Benchmark-Judge: neben Ollama-Modellen kann ein lokal installiertes Agent-CLI bewerten. Angebunden ist Codex (`--bench-judge codex` oder `codex:MODELL`). Die Schicht ist tabellengesteuert (`CLI_JUDGES`); ein weiteres CLI braucht nur Fundorte, Prüfaufrufe, Aufruf und Ausgabeleser.
- Systemunabhängige Erkennung: `LLMTOP_CODEX_BIN` (auch in `.env`), `PATH`, dann übliche Orte (`~/.local/bin`, npm-, bun-, volta-, cargo-, nvm-Verzeichnisse, `/usr/local/bin`, Desktop-App-Ordner unter `/usr/lib/*/resources` und `/opt/*/resources`). Geprüft werden Version, `exec --help` (nur unterstützte Optionen werden verwendet, so laufen ältere und neuere Codex-Versionen) und `login status`; Status `bereit`, `nicht gefunden`, `nicht angemeldet` oder `defekt`, 60 Sekunden zwischengespeichert.
- Aufruf: `codex exec` mit Prompt über stdin in leerem Temp-Ordner, `-s read-only`, `--ephemeral`, `--ignore-user-config`, `--ignore-rules`, strengem `--output-schema`, `--json` für Verbrauch und Fehlergründe. Eigene Prozessgruppe, Zeitlimit 180 s, Abbruch beendet die ganze Gruppe; `LLMTOP_*` bleibt dem Kindprozess verborgen. Fehlergründe (etwa nicht unterstütztes Modell) erscheinen lesbar je Aufgabe.
- Extern gekennzeichnet: Hinweis vor dem Lauf im Textmodus, in der TUI und in der Weboberfläche; die Sitzung speichert `source`, `label`, `external`, CLI-Version und Verbrauch (`usage`: Aufrufe, Eingabe-/Ausgabe-Tokens). Ollama-Judges bleiben unverändert (auch das Sitzungsformat).
- Neue Option `--bench-judges` zeigt alle Judge-Quellen mit Status, Version und Fundort. `--bench-judge` und `--bench-rejudge` prüfen die Quelle vor dem Start („nicht angemeldet (codex login)“ statt Fehlern je Aufgabe).
- TUI: Zeile „Judge-Quellen“ in der Auswahl; Taste `j` wechselt durch „ohne“, Ollama-Modelle und bereite CLIs; `r` prüft die CLIs neu; die Ergebnisansicht nennt den Judge im Kopf.
- Weboberfläche: Judge-Auswahl gruppiert (Ollama lokal / Agent-CLI extern, nicht verfügbare Quellen ausgegraut), Feld für das CLI-Modell, Hinweiszeile zur Datenweitergabe, Liste der Quellen mit Status und Fundort. Lauf, Warteschlange, Sitzungsliste und Ergebnis zeigen „extern“, CLI-Version, Bewertungszähler und Tokenverbrauch. `/api/bench/options` liefert `judges` und `answer_limit`, `/api/bench/start` und die Sitzungsliste `judge_label`/`judge_external`.
- Tests: 8 neue Tests mit einem Codex-Ersatzprogramm (Erkennung über Variable, PATH und Home, ältere Versionen, nicht angemeldet, defekt, Fehlergründe, Zeitlimit und Abbruch mit Prozessende, Textmodus, TUI-Ansicht, Web-API); `_bench_environment` verweist `LLMTOP_CODEX_BIN` auf eine nicht vorhandene Datei, damit Tests nie das echte Codex ansprechen.

### 2.5.24 — 06.12.2026

- Weboberfläche, laufender Benchmark: neue Tabelle „Warteschlange“ mit allen gewählten Modellen (fertig / läuft / wartet, Aufgaben je Modell, Ø Score, Ø t/s, Fehler; Judge-Modell als letzte Zeile). Der Kopf zeigt zusätzlich Kategorie, Wiederholung, Ø Score und Ø t/s des aktuellen Modells, Profil, Pause, Judge-Fortschritt und Code-Ausführung. `/api/bench/state` liefert dafür `model_stats`.

### 2.5.23 — 06.12.2026

- Weboberfläche, Benchmark „Neuer Lauf“: Modelltabelle per Klick auf den Spaltenkopf sortierbar (Modell, Parameter numerisch, Quantisierung, Größe, Kontext, Fähigkeiten, VRAM); Standard ist Name aufsteigend statt der zufälligen Ollama-Reihenfolge. Fehlende Werte stehen immer am Ende.

### 2.5.22 — 06.12.2026

- Weboberfläche, Reiter Ollama: Button „Alle aktualisieren“ (`POST /api/ollama/update-all`) lädt alle installierten Modelle nacheinander neu und zeigt je Modell „aktualisiert“ oder „bereits aktuell“ (Digest-Vergleich). Lokal erstellte Varianten ohne Registry-Eintrag erscheinen als Fehler. Test ergänzt.

### 2.5.21 — 06.12.2026

- Benchmark: neues Profil `hard` (CLI `--bench-profile hard`, TUI-Taste `p`, Weboberfläche, Preset `schwer`) mit 29 schweren Aufgaben in allen 10 Kategorien und Teilpunkten je Teilergebnis. Eigene Suite-ID; `quick` und `full` sind unverändert (gleiche Suite-IDs).
- Neue Prüfer: mehrere beschriftete Zahlen, kombinierte Marker, verschachteltes JSON (jedes Feld einzeln, Listen mit bestem Gegenstück und Reihenfolge), Regelprüfer für gleichzeitige Vorgaben (Zeilen, Akrostichon, Sätze, Absätze, Wortzählung, Pflichtinhalte …), mehrere Werkzeugaufrufe (beliebige Reihenfolge, Abzug für überzählige), Werkzeugverzicht. Code-Tests können erwartete Ausnahmen prüfen (`!ValueError`).
- Aufgaben können einen Nachrichtenverlauf (Werkzeugkette), ein eigenes Kontextfenster und ein längeres Zeitlimit mitbringen.
- Ergebnis: Hinweis „Decke erreicht“, wenn mindestens zwei Modelle ≥ 99 Punkte haben (Weboberfläche, TUI, Textausgabe), mit Verweis auf `hard`.
- Tests: Referenzlösungen für alle 29 Aufgaben (1,0) und Fehlantworten (Teilpunkte), Eindeutigkeit der Logikrätsel per Brute Force, unveränderte Suite-IDs von `quick`/`full`, Payload mit Verlauf und Kontext, Ausnahme-Tests im Code-Harness, Profilwechsel und Deckenhinweis.

### 2.5.20 — 06.12.2026

- Weboberfläche breiter: Inhalt nutzt die Fensterbreite bis 2400 px statt fest 1440 px, der Seitenrand wächst mit (`--page-max`, `--gutter`). Bei 1920 px liefen Runs-Tabelle, Benchmark-Modelltabelle, Ollama-Modellliste und Konfigurations-Snippet vorher über.
- Monitor: Status-Spalte mit sinnvoller Breite (360–520 px), Verlauf in der rechten Spalte statt darunter – keine Leerfläche neben dem Status-Panel.
- Benchmark: Sitzungsliste wächst mit (300–460 px); ab 2100 px stehen Ergebnis und Kategorien nebeneinander; Kategorienköpfe brechen um.
- Ollama: Konfigurationsspalte wächst mit (420–620 px) und stapelt unter 1360 px; das Snippet bricht um statt zu scrollen.
- Schmalere Fenster: Tabellenzellen kompakter; unter 1400 px entfallen Prompt/Prefill in den Runs sowie Prefill/Laden in der Rangliste; lange Quellen werden gekürzt (Tooltip), Fähigkeiten und VRAM-Hinweis brechen um. Detailfenster wächst auf breiten Bildschirmen bis 760 px.
- Ohne waagerechtes Scrollen geprüft bei 375, 1280, 1440, 1920 und 2560 px.

### 2.5.19 — 06.12.2026

Umsetzung des TUI-Reviews (Haupt-TUI und Benchmark-Ansicht):

- Leistung: Neuzeichnen nur bei neuen Messwerten, Tastendruck oder einmal je Sekunde; Gruppierung und Spaltenbreiten der History werden zwischengespeichert, die Run-History nur bei geänderter Datei neu gelesen. Leerlauf-CPU bei 0,5 s Intervall von 12 % auf 2 % (gemessen), Zeichnen von 13–24 ms auf 0,3–5 ms.
- Layout: Höhen werden nach Inhalt verteilt; geladene Modelle verschwinden nicht mehr (Kurzzeile bei wenig Platz, korrekte „weitere“-Angabe), die History bekommt den restlichen Platz (100×30 zeigt 8 statt 1 Eintrag). Keine Trennzeile zwischen GPUs, kein leerer Kopfbereich.
- Spalten: Quelle und Kontextbalken werden zuerst gekürzt, das Modell danach (Gruppenanzahl ×N bleibt sichtbar), Zahlen nie – stattdessen entfallen Spalten; Kürzungen mit `…`. Der Kontext-Prozentwert bleibt immer sichtbar. Quellkennung `source_run_id` erscheint als „Quelle“.
- Modellkarten überlappen nicht mehr mit der Entladezeit (Runner/Kontext entfallen zuerst).
- `Esc` ohne 1-s-Verzögerung; Farben nutzen den Terminalhintergrund statt Schwarz.
- Fokus (`a`) ist im Abschnittstitel hervorgehoben; Fußzeile nach Priorität mit `q`/`h` immer sichtbar, neu „a fokus“.
- Verbrauch auch für Benchmark- und direkte Client-Runs; Zeiten in Ortszeit, schmal mit Datum für ältere Runs; Kompaktansicht zeigt die wichtigste GPU mit VRAM; fester iGPU-Speicher neutral; Detailfenster mit beschrifteten Kernwerten vor den Rohdaten; Mausbedienung (Rad, Klick, Doppelklick).
- Benchmark-Ansicht: Abbruch mit Rückfrage; Kategorien-Raster mit Abstand; Ortszeit statt UTC (auch in `--bench-show`/`--bench-list`); Watt/°C älterer Sitzungen aus Aufgabenwerten; reine Embedding-Modelle markiert und nicht wählbar (auch Weboberfläche und API); Laufansicht mit Restzeit, CPU-Leistung/-Temperatur und allen GPUs, ohne die Sitzung des Runner-Threads zu lesen; `l` öffnet eine Sitzungsliste; Hilfe mit `h`; Fußzeilen nach Priorität.
- Code: doppelte Leistungs-, Status- und Energielogik zusammengeführt; `is_uma_gpu`/`primary_gpu` in `llmtop_sources.py`.
- Tests: Fußzeile, Spaltenverteilung, Ortszeit, Energiequellen, Layout bei 26–32 Zeilen, Cache, Fokus, Abbruch-Rückfrage, Embedding-Modelle, abgeleitete Leistung, Kategorien-Raster und Sitzungsliste.

### 2.5.18 — 06.12.2026

Umsetzung des UI/UX- und Code-Reviews der Weboberfläche:

- Sicherheit: Auch mit `--web-bind 0.0.0.0` wird der `Host`-Header geprüft (IP-Adressen, `localhost`, eigener Rechnername, neue Option `--web-allow-host`); DNS-Rebinding kann Seite und Token nicht mehr lesen.
- Last: Die Run-History wird nur im Bereich Runs geladen und per ETag (`304`) abgeglichen statt alle 5 s 800 KB zu übertragen. `/api/bench/state` enthält die vollständige Sitzung nicht mehr (`session_status` statt `session`).
- Bedienung: Ansichten werden per DOM-Abgleich aktualisiert statt neu erzeugt; Klicks gehen beim sekündlichen Aktualisieren nicht mehr verloren, Balken animieren wieder.
- Benchmark-Fortschritt zählt im Server (`tasks_done`/`tasks_total`); er hängt nicht mehr bei über 400 Aufgaben und erreicht 100 %, wenn ein Modell nach Fehlern übersprungen wird.
- Server nicht erreichbar: Abfrageabstand wächst bis 30 s, Anzeige wird abgeblendet und nennt den Zeitpunkt der letzten Werte.
- API: POST-Bodies müssen JSON-Objekte sein (sonst 400 statt 500); Modellnamen müssen Text sein; `models` beim Benchmark-Start muss eine Liste sein.
- Barrierefreiheit: Tabellenzeilen, Sitzungskarten und Sortierköpfe per Tastatur (Tab, Enter/Leertaste), Modellauswahl im Benchmark per Checkbox erreichbar, Reiter mit `tabpanel`/`aria-controls` und Pfeiltasten, Detailfenster als Dialog mit Fokusführung und `inert` im geschlossenen Zustand, Beschriftungen für Such- und Formularfelder; Kontrast von Hinweistexten (beide Themes) sowie Cyan/Amber im hellen Theme auf mindestens 4,5 : 1 angehoben.
- Konfigurations-Snippet: ohne HTTPS/localhost wird der Text markiert (bzw. per Ersatzweg kopiert) statt „nicht möglich“.
- Kleinigkeiten: Sitzungsliste zeigt `think an/aus` statt `true/false`; Aktionen der Ollama-Modellliste bleiben beim waagerechten Scrollen sichtbar, Tastenhinweise entfallen auf schmalen Bildschirmen; feste iGPU-Speicherbereiche werden neutral dargestellt und verfälschen den VRAM-Verlauf nicht; Runs-Bereich mit nur einem Scrollbereich; ein Download, der beim Abbrechen bereits fertig ist, bleibt „fertig“.
- Tests: Host-Prüfung, ungültige Bodies, ETag, Fortschrittszähler, Download-Abschluss, VRAM-Verlauf ohne iGPU, Barrierefreiheits-Marker.

### 2.5.17 — 06.12.2026

- Weboberfläche: neuer Reiter **Ollama** (Taste `4`) zur Verwaltung des Ollama-Servers. Modelle herunterladen (mit Fortschritt, Rate, Restzeit, Abbrechen), laden (wählbares `keep_alive`, Embedding-Modelle über `/api/embed`) und entladen, löschen (mit Rückfrage), kopieren und als Variante mit eigenen Parametern (`num_ctx`, `num_predict`, `temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty`, `seed`, `num_gpu`, `num_thread`) und System-Prompt anlegen; Details aus `/api/show`. Laden, Entladen und Löschen sind während eines Benchmarks gesperrt.
- Panel **Konfiguration**: liest die Umgebungsvariablen des lokalen Ollama aus Docker (`docker inspect`), `/proc/<pid>/environ` oder `ollama.service` samt Drop-ins und erklärt die wichtigsten Variablen mit Standardwert. Änderungen ergeben ein kopierbares Snippet für Docker Compose, `docker run` oder `systemctl edit`; llmtop schreibt selbst nichts.
- Neue Endpunkte `GET /api/ollama/{models,show,pulls,config}` und `POST /api/ollama/{pull,pull/cancel,pull/clear,delete,copy,create,load,unload}` (Token-geschützt wie der Benchmark).
- Tests: Verwaltung gegen den Mock-Ollama (Laden, Entladen, Kopieren, Variante, Löschen, Sperre während Benchmark, Download mit Fortschritt und Fehler) sowie das Auslesen der systemd-Konfiguration.

### 2.5.16 — 06.12.2026

- Weboberfläche, Benchmark-Lauf: Power und Temperatur im Sensorfeld erscheinen als farbige Balken wie CPU, RAM und GPU (Power relativ zur gemeldeten Grenze, ersatzweise 65 W CPU / 115 W GPU; Temperatur nach den Schwellen 70/85 °C).

### 2.5.15 — 06.12.2026

- Weboberfläche, Benchmark-Lauf: Das Sensorfeld zeigt jetzt CPU-Power und -Temperatur sowie alle GPUs (Last, VRAM, Power, Temperatur), nicht mehr nur die erste GPU. Die Aufgabenübersicht eines Modells nennt Leistung und Höchsttemperatur.
- Ältere Sitzungen ohne die neuen Zusammenfassungsfelder leiten Watt und °C in der Ergebnistabelle aus den gespeicherten Aufgabenmetriken ab (CPU-Werte gibt es dort erst ab 2.5.13).

### 2.5.14 — 06.12.2026

- Intel-iGPUs: Fehlt `gt_busy_percent`, wird die GPU-Auslastung aus der RC6-Ruhezeit (`card*/power/rc6_residency_ms`, ersatzweise `card*/gt/gt*/rc6_residency_ms`) genähert; die erste Messung bleibt `n/a`. Nur auf Basis des sysfs-Layouts geprüft, nicht an echter Intel-Hardware.
- Tests: RC6-Auslastung gegen ein nachgebautes sysfs.

### 2.5.13 — 06.12.2026

- Benchmark: Leistung und Temperatur werden je Modell angezeigt, soweit Sensoren vorhanden sind. Der Systemsampler erfasst zusätzlich CPU-Power und CPU-Temperatur; die Zusammenfassung enthält `gpu_power_med_w`, `cpu_power_med_w`, `gpu_temp_max_c` und `cpu_temp_max_c` (Median der Aufgaben-Mittelwerte beziehungsweise Höchstwert).
- Weboberfläche und curses-Ansicht: neue Spalten „Watt“ und „°C“ (GPU, ersatzweise CPU; sortierbar, Tooltip zeigt beide), Aufgabendetails mit GPU-/CPU-Power und -Temperatur, Modelldetail mit eigener Zeile. In der curses-Tabelle stehen die Spalten ganz rechts und fallen bei schmalen Terminals zuerst weg.
- Tests: Zusammenfassung mit CPU-Ersatzwerten, Sensorzeile, Sampler-Schlüssel.

### 2.5.12 — 06.12.2026

- Benchmark: Denkeinstellung modellabhängig (`think_plan()` in `llmtop_bench.py`). Modelle ohne Denkfähigkeit erhalten kein `think` mehr (zuvor HTTP-400-Abbrüche), gpt-oss wird bei „aus“ auf `low` gesetzt, bei HTTP 400 folgt eine Wiederholung ohne `think`.
- Denkmodelle bekommen ohne ausdrückliches `num_predict` 4096 Tokens Reserve und das doppelte Zeitlimit je Aufgabe; der Cold-Start wartet bis 300 s auf das Laden. Das Preset `mit-denken` setzt nur noch `think an` (kein festes `num_predict`/`num_ctx` mehr), damit es für alle Modelle gilt.
- Tests: Fähigkeitsabhängigkeit der Denkplanung; Mock-Modelle melden `thinking`.

### 2.5.11 — 06.12.2026

- Benchmark-Judge: Der Aufruf schaltet das Denken aus (`think: false`) und erlaubt 1024 statt 400 Ausgabe-Tokens. Denkmodelle (etwa `gemma4:12b`) verbrauchten das alte Limit beim Nachdenken, lieferten eine leere Antwort und fielen als Judge komplett aus.
- Judge-Fehler sind sichtbar: Je Aufgabe speichert die Sitzung den Grund (`judge_error`), `session["judge"]` zählt `rated`, `failed` und `total`. Der Bericht zeigt „n von m bewertet“, die Spalte `Judge` bleibt bei Ausfall mit `n/a` stehen, die Aufgabendetails nennen den Grund, und ein Hinweis fasst die häufigste Ursache zusammen. Nach wiederholten Fehlern abgebrochene Bewertungen gelten als „nicht versucht“.
- Ein Rejudge ersetzt Hinweise früherer Judge-Läufe, statt sie anzuhängen („Judge wegen wiederholter Fehler abgebrochen“ blieb zuvor stehen).
- Weboberfläche: Judge-Kachel mit „n/m bewertet“, Fehlermarkierung in der Aufgabentabelle und im Detail, Sitzungsliste nennt unvollständige Bewertungen; der Fortschrittszähler zählt Fehlschläge getrennt.
- Tests: Mock-Denkmodell als Judge, Fehlergründe, Zählung, Anzeige und Ersetzen alter Hinweise.

### 2.5.10 — 06.12.2026

- Benchmark: **Presets** für typische Ziele – `standard`, `ohne-denken`, `mit-denken`, `belastbar`, `streuung`, `schnelltest`. Sie belegen Profil, Kategorien, Wiederholungen, Pause und Modellparameter vor (Konstante `PRESETS`, Funktion `apply_preset()` in `llmtop_bench.py`); es gibt keine neue Konfigurationsdatei und keine eigene Speicherung, Suite-ID und Sitzungsdaten ergeben sich wie bei manuell gewählten Werten.
- Kommandozeile: `--bench-preset NAME` (nur mit `--bench`, auch für die interaktive Ansicht); ausdrücklich gesetzte `--bench-*`-Optionen haben Vorrang vor dem Preset, unbekannte Namen werden mit Exit 2 abgelehnt.
- Weboberfläche: Auswahl „Preset laden …“ im Bereich *Ablauf*, die Profil, Aufgaben, Wiederholungen, Pause und Parameter setzt und eine Kurzbeschreibung zeigt; `/api/bench/options` liefert die Presets.
- `streuung` entfernt den festen Seed, weil Wiederholungen bei Temperatur > 0 mit Seed 42 sonst identische Antworten ergäben.
- Tests: Preset-Katalog (gültige Werte, `standard` = unveränderte Suite-ID, Vorrang ausdrücklicher Werte, Hilfetext) und CLI-Läufe gegen Mock-Ollama.

### 2.5.9 — 06.12.2026

- Benchmark: neue Einstellung **think** (`auto` = Modellstandard, `an`, `aus`). Sie wird als `think` im `/api/chat`-Request an Ollama übergeben und löst das Problem, dass Denkmodelle ihr Ausgabelimit beim Nachdenken aufbrauchen und wegen leerer Antworten 0 Punkte erhalten. Der Kaltstart-Request bleibt unverändert.
- Kommandozeile: `--bench-think {an,aus,auto}` und `--bench-num-predict N` (1–131072); beide nur mit `--bench`, auch für die interaktive Benchmark-Ansicht (Anzeige in der Auswahlzeile).
- Weboberfläche: Auswahlfeld `think` unter „Erweiterte Einstellungen“; die Sitzung speichert und zeigt den Wert, „Einstellungen übernehmen“ stellt ihn wieder her.
- `run_settings()` liefert jetzt `(options, keep_alive, num_predict, think)`; `suite_id()` und `build_payload()` nehmen `think` als letztes Argument. Ohne `think` bleiben Suite-ID und Payload unverändert, gespeicherte Sitzungen bleiben vergleichbar; `think an`/`aus` ergibt eine eigene Suite-ID.
- Tests: neue Fälle für `think` (Normalisierung, Suite-ID, Payload, CLI-Lauf gegen Mock-Ollama, Web-Lauf); die Testumgebung wird pro Test gesichert, damit `load_dotenv` die echte `.env` nicht in spätere Tests trägt.

### 2.5.8 — 01.12.2026

- Weboberfläche, Benchmark „Neuer Lauf“: Die Modellparameter liegen eingeklappt unter **Erweiterte Einstellungen**. Die Kopfzeile zeigt auch geschlossen, welche Werte angepasst sind („2 angepasst · temperature 0.7 · seed Modell“); der Zustand bleibt im Browser gespeichert, „Einstellungen übernehmen“ öffnet den Bereich bei angepassten Parametern. Aufgaben und Ablauf teilen sich die frei gewordene Breite.
- Ergebnisliste: breiter (390 px, ab 1280 px Fensterbreite 340 px) und nach Tagen gruppiert (Heute, Gestern, Datum). Jede Sitzung zeigt Uhrzeit, Profil, Suite-ID, Status, die besten drei Modelle mit Qualitätsbalken, Qualität und Median-Tok/s, „+ n weitere“, Aufgaben × Wiederholungen, Modellzahl, Dauer, Judge, Anzahl der Hinweise sowie angepasste Parameter.
- API: `/api/bench/sessions` liefert je Sitzung zusätzlich `results` (je Modell Qualität, Judge, Tok/s, TTFT, Energie, Zeit), `duration_s`, `repeat`, `warnings`, `gpus`, `settings` und `changed_settings`.
- Ergebnis: Kopfkacheln mit Dauer und kompakterer Schrift; auf schmalen Bildschirmen entfällt der Vergleichshinweis in der Kopfzeile.
- Tests: 94 Tests; erweitert um die neuen Sitzungsfelder (Reihenfolge der Modelle, geänderte Parameter) und den eingeklappten Bereich.

### 2.5.7 — 01.12.2026

- Weboberfläche, Monitor: zeigt nur noch aktuelle Daten. „Letzte Runs“ entfällt (bleibt im Bereich Runs). Neu angeordnet: Status links, rechts **Aktueller Run** und Ollama, darunter **Verlauf** über die volle Breite.
- Neu: Panel **Aktueller Run** mit Kennzahlen (Laufzeit, TTFT, Prompt, Ausgabe, Tok/s, Kontext mit Balken, Energie) und vier Liniendiagrammen über die Laufzeit des Runs: Ausgabe-Tokens, Tok/s, GPU-Last, Leistung GPU+CPU. Mehrere aktive Runs sind umschaltbar. Der Server führt dafür je Live-Run eine Zeitreihe (`RunTracker`, bis 30 min); Tokens nur aus Meldungen der Quelle, Energie bis zum eigenen Messwert aus gemessener Leistung aufsummiert (`~`).
- Neu: einstellbare Modellparameter für Benchmarks aus der Weboberfläche (`temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty`, `seed`, `num_ctx`, `num_predict`, `keep_alive`) mit Validierung (`llmtop_bench.run_settings`). Standardwerte ergeben die bisherige Suite-ID; abweichende Werte eine eigene. Gespeichert in `options` der Sitzung; die Sitzungsliste markiert angepasste Läufe, das Ergebnis zeigt die Parameter, „Einstellungen übernehmen“ lädt sie in einen neuen Lauf. Hinweise bei `num_ctx` über der Modellgrenze und unter 8192 mit Langkontext-Aufgaben.
- Benchmark-Ansicht neu angeordnet: kompakte, mitlaufende Sitzungsleiste (passt in die Fensterhöhe, scrollt intern) und Hauptbereich mit den Ansichten Neuer Lauf, Laufender Benchmark und Ergebnis. „Neuer Lauf“ zeigt die Modelle als Tabelle mit Details aus `/api/show` (maximaler Kontext, Fähigkeiten) und passt bei 1280×720 ohne Scrollen ins Bild.
- Fehlerkorrektur: `0.0` und `0` (bzw. `1.0`/`1`) gelten als gleicher Parameterwert und ändern die Suite-ID nicht. Unerwartete Fehler bei POST-Anfragen liefern HTTP 500 statt eines Verbindungsabbruchs. Mobil kein horizontaler Überlauf durch die Kontext-Kachel.
- Tests: 94 Tests, neu für Parametervalidierung und unveränderte Suite-ID, Parameter in Ollama-Payload und Sitzung über die Web-API, Run-Zeitreihen sowie eine statische Prüfung, dass alle aufgerufenen Funktionen der Seite definiert sind.

### 2.5.6 — 30.11.2026

- Weboberfläche, Monitor: Hardware-Metriken getrennt in **Status** (nur Balken und aktuelle Werte; System- und GPU-Abschnitt in einem Panel) und **Verlauf** (nur Liniendiagramme). Balken und Linien werden nicht mehr gemischt; auch die Sensorspalte des laufenden Benchmarks zeigt nur noch Balken.
- Verlauf: eigene Diagramme für CPU-Last, RAM, GPU-Last, VRAM, CPU-/GPU-Power und neu CPU-/GPU-Temperatur, jeweils mit fester Zeitachse (−2 min bis jetzt, rechts bündig), fester Y-Skala (0–100 % bzw. °C, Power bis zur Grenze gerundet), Rasterlinien und Achsenbeschriftung; Messlücken unterbrechen die Linie. Diagramme ohne Quelle entfallen; bei mehreren GPUs Maximum bzw. Summe (beschriftet). Mobil zweispaltig.
- Fehlerkorrektur: Die Kategorie-Zähler im Benchmark-Formular erhielten durch eine Klassenkollision fälschlich einen Rahmen; „Letzte Runs“ im Monitor wurde rechts abgeschnitten (TTFT- und Details-Spalte dort entfallen, Gruppendetails bleiben im Bereich Runs).

### 2.5.5 — 30.11.2026

- Weboberfläche: Die Run-History (Bereich Runs und „Letzte Runs“ im Monitor) gruppiert jetzt wie die TUI – Open WebUI nach Chat-ID, Pi nach Session, Hermes nach Lineage/Session, Benchmark-Runs nach Sitzung. Der Server nutzt dafür `build_history_groups` der TUI, sodass beide Ansichten identisch gruppieren. Gruppenzeilen (`▸`, `Modell ×N`) zeigen die Werte des neuesten Runs sowie Summen für Dauer und Energie; Klick klappt auf, „alle aufklappen“/„alle zuklappen“ schaltet alle Gruppen; „Details“ zeigt Gruppensummen und ein Balkendiagramm der Tokens je Run. Filter und Sortierung wirken auf Gruppen, Kennzahlen weiter auf Einzelruns.
- API: `/api/history?group=1` liefert die Gruppen; ohne Parameter bleibt die flache Liste.
- Tests: 90 Tests, neu für die Gruppierung über die Web-API (WebUI-Chats trotz gleicher Session getrennt, Summen, Reihenfolge).

### 2.5.4 — 30.11.2026

- Neu: `--web` startet eine lokale Weboberfläche (neues Modul `llmtop_web.py`, nur Standardbibliothek) mit drei Bereichen: Monitor (CPU, Power, Temperatur, RAM, GPUs mit Verlaufslinien, geladene Modelle, aktuelle und letzte Runs), Runs (sortier- und filterbare Run-History mit Kennzahlen und Detailansicht) und Benchmark (Auswahl, Laufzeitschätzung, Live-Fortschritt mit Abbruch, Sitzungsliste, Rangliste mit Vergleich, Kategorie-Matrix, Aufgabendetails mit gespeicherter Antwort). Tasten `1`/`2`/`3` bzw. `b` wechseln die Bereiche.
- Neu: `--web-bind` (Standard `127.0.0.1`) und `--web-port` (Standard `11436`); `--energy-rapl-sudo` ist zusätzlich mit `--web` erlaubt.
- Sicherheit: Host-Header-Prüfung gegen DNS-Rebinding, Sitzungstoken für schreibende Endpunkte, begrenzte Anfragegröße und restriktive Content-Security-Policy.
- `packaging/build_deb.sh` enthält `llmtop_web.py`.
- Tests: 89 Tests, neu für Seite ohne externe Ressourcen, Host-/Token-Schutz, Status-, History- und Options-Endpunkte, Startvalidierung, vollständigen Benchmark-Lauf und Abbruch über die API sowie die `--web-*`-Optionsprüfung.

### 2.5.3 — 30.11.2026

- Neu: Taste `b` öffnet aus der Haupt-TUI die Benchmark-Ansicht. Dort führt `q` („q zurück“) wieder in die TUI; ein laufender Benchmark wird wie bisher zuerst mit `q` abgebrochen. Der lokale Collector und die Adapter laufen während des Benchmarks weiter, sodass keine Pi-, Open-WebUI- oder Hermes-Ereignisse verloren gehen. Fehler oder `Strg+C` in der Benchmark-Ansicht führen zurück in die TUI.
- Fußzeile und Hilfe nennen `b bench` beziehungsweise „Benchmark öffnen“.
- Tests: 82 Tests, neu für den Wechsel TUI → Benchmark → TUI mit demselben Collector, Fußzeile/Hilfe und die Rücksprung-Beschriftung.

### 2.5.2 — 30.11.2026

- Fehlerkorrektur: `run.jsonl`, die Run-History und `bench.jsonl` werden zusätzlich zur Threadsperre prozessübergreifend per `fcntl.flock` auf `<datei>.lock` gesperrt. TUI-Collector, `--chat`, `--bench` und ein eigenständiger Collector verlieren dadurch keine Einträge mehr beim gleichzeitigen Schreiben; ohne `fcntl` oder schreibbares Verzeichnis bleibt die Threadsperre.
- Fehlerkorrektur: Der Pi-Adapter wird nur noch installiert, wenn `~/.pi` existiert (wie in der README beschrieben), und unveränderte Dateien werden nicht neu geschrieben. Hilfe zeigt „installiert“ statt „aktiv“.
- Fehlerkorrektur: Scheitert die optionale Docker-Gateway-Adresse, bleibt der Loopback-Collector aktiv. Collector-Verbindungen haben ein Socket-Timeout von 10 s.
- Kopfzeile: Der Statuspunkt heißt „Collector“ statt „WebUI“; im schmalen Layout entfällt die doppelte Versionszeile.
- Fußzeile: `h help` steht vorn und bleibt in schmalen Terminals sichtbar; `↵ details` und `s ▴▾ sort` ersetzen „▴▾ return“. Die Hilfe nennt zusätzlich Enter, Esc und Leertaste; die Beschriftungsspalte passt für „Hermes Adapter“.
- Detail-Overlay: Titel „Run-Details“ für Einzelruns, deutscher Status, gerundete Gleitkommawerte und einheitliche Ausrichtung langer Feldnamen.
- Modellkarte: `… MiB VRAM · … MiB RAM` statt unbeschriftetem `… / … MiB`.
- Kompaktansicht: Modellanzahl und Run-Status in einer Zeile; bei 40×18 sind dadurch History-Zeilen sichtbar.
- Onboarding: `localhost` wird nicht zusätzlich zu erreichbarem `127.0.0.1` angeboten; Hinweis, dass die Suche einige Sekunden dauern kann.
- Benchmark-Ansicht: „1 Modell“ statt „1 Modelle“, Hinweis „(bewertet sich selbst)“ bei der Judge-Auswahl, volle Kategorienamen und Abstand zwischen Balken und Wert im Ergebnis.
- `bug-report.md` liegt jetzt unter `plan/2026-11-02_bugreport-pi-live-metriken.md` (AGENTS.md §3).
- README: `--chat` gibt die Ollama-Antwort als NDJSON aus; Esc/Leertaste schließen das Overlay; Ablaufzeit- und Modellkarten-Format dokumentiert.
- Tests: 79 Tests, neu für prozessübergreifende Sperre, Pi-Installationsbedingung, Collector-Teilfehler, Loopback-Duplikat, Overlay-Format und History im Mindestterminal.

### 2.5.1 — 30.11.2026

- Fehlerkorrektur: `--interval` wird auf 0,2–60 s begrenzt; `inf` und `nan` werden mit Exit 2 abgelehnt (vorher Absturz des Sampler-Threads mit `OverflowError`).
- Fehlerkorrektur: In der Kompaktansicht (unter 26 Zeilen) erscheinen Hilfe und Detail-Overlay wieder; vorher schalteten `h` und Enter den Zustand unsichtbar um. Passt die Hilfe nicht, entfallen Sensorquellen, danach werden Tastenzeilen gekürzt. Die Kompaktansicht zeigt jetzt auch aktuelle Runs von Ollama CLI und Bench.
- Fehlerkorrektur: Die beim Zeichnen begrenzten Scrollstände von aktuellen Runs und Detail-Overlay werden in den Zustand übernommen; nach Überscrollen bleiben keine Tastendrücke mehr wirkungslos.
- Fehlerkorrektur: Die Gruppenkennung im Overlay zeigt bei Einzelruns `Run <id>` statt der internen Darstellung `Run group:('`.
- Fehlerkorrektur: Die Entladezeit geladener Modelle wird ab einer Stunde als `h:mm h`, ab einem Tag in Tagen und ab einem Jahr (z. B. `keep_alive -1`) als „dauerhaft geladen“ angezeigt statt in ungebremsten Minuten.
- Fehlerkorrektur: Benchmark-Code-Aufgaben übergeben die Ergebniskennung über stdin statt über `sys.argv`; die gemeldete Zahl bestandener Tests wird auf `0..Testanzahl` begrenzt, sodass die Qualität nicht über 1,0 steigen kann.
- `--once` kennzeichnet den RAM-Wert als freien Speicher („… GiB frei“), wie in der TUI.
- Tests: 73 Tests, neu für Intervallgrenzen, Kompaktansicht mit Hilfe und Overlay, Scrollbegrenzung, Gruppenkennung, Entladezeit und gefälschte Benchmark-Ergebnisse.

### 2.5.0 — 29.11.2026

- Neu: Benchmark für lokale Ollama-Modelle (`--bench`). Neues Modul `llmtop_bench.py` mit versioniertem Aufgabenkatalog (10 Kategorien, Profile `quick` und `full`), deterministischen Prüfern (Zahl, Zuordnung, Reihenfolge, Faktenliste, JSON, Formregeln, Zusammenfassung, E-Mail, Werkzeugaufruf, Code mit begrenzter Ausführung), Runner mit Kaltstart, Entladen, Systemsampler und Energiemessung sowie optionalem Judge-Modell (`--bench-judge`, `--bench-rejudge`), getrennt von der Qualität.
- Neue Optionen: `--bench`, `--bench-models`, `--bench-categories`, `--bench-profile`, `--bench-repeat`, `--bench-judge`, `--bench-no-exec`, `--bench-cooldown`, `--bench-list`, `--bench-show`, `--bench-rejudge`. `--energy-rapl-sudo` gilt jetzt auch für `--bench`. Mit Terminal öffnet `--bench` eine eigene curses-Ansicht (Auswahl, Lauf, Ergebnis mit sortierbarer Tabelle, Detail-Overlay und Vergleich mit der letzten Sitzung gleicher Suite), mit `--once` oder ohne Terminal läuft der Textmodus. Exit-Codes: 0, 1, 130.
- Sitzungen werden in der begrenzten Datei `bench.jsonl` (100 Sitzungen, 4 MB, `LLMTOP_BENCH_FILE`) gespeichert, einschließlich auf 2 000 Zeichen gekürzter Antworten; Bench-Runs erscheinen inhaltsfrei mit Quelle `bench` in der Run-History, gruppiert nach Sitzung.
- `run_ollama_request` erhält rückwärtskompatible Schlüsselwortparameter (`echo`, `source`, `extra`, `collector`, `cancel_event`, `timeout`, `max_seconds`, `record_history`, `on_chunk`); `--chat` und `--generate` verhalten sich unverändert. `bench` ist eine zulässige Run-Quelle.
- `packaging/build_deb.sh` installiert `llmtop_bench.py`; `AGENTS.md` führt das sechste Quellmodul, die Datenausnahme für `bench.jsonl` und den begrenzten Python-Prozess als etablierten Aufruf.
- Tests: 67 Tests, darunter Prüfer mit Musterantworten für jede Aufgabe, Mock-Ollama für Runner, Abbruch, Judge und CLI sowie die curses-Ansicht mit Terminal-Ersatz.

### 2.4.1 — 29.11.2026

- Eine vorhandene `.env` (aktuelles Verzeichnis, sonst `~/.config/llmtop/.env`) mit `LLMTOP_COLLECTOR_TOKEN` wird beim Erststart automatisch in die Onboarding-Konfiguration übernommen; das interaktive Onboarding entfällt. Bereits gesetzte Konfigurationswerte bleiben unverändert. Damit läuft das per Debian-Paket installierte `llmtop` ohne `.env` im Arbeitsverzeichnis weiter mit demselben Collector-Token.

### 2.4.0 — 29.11.2026

- Erstes Release mit Debian-Paket: `packaging/build_deb.sh` baut `llmtop_2.4.0_all.deb` (Architektur `all`, Abhängigkeit `python3 (>= 3.9)`, Installation nach `/usr/lib/llmtop`, Befehl `/usr/bin/llmtop`). Das Paket liegt dem GitHub-Release `v2.4.0` bei.
- Zusammenfassung seit 2.3.93: Ollama-Abfrage in eigenem Thread, Adapter-Installation und Onboarding in `llmtop_adapters.py`, korrigierte Tok/s-Anzeige von History-Gruppen, `status.md` auf aktuellen Stand und Grenzen reduziert, Tests ohne pytest lauffähig.

### 2.3.97 — 29.11.2026

- `status.md` enthält nur noch den aktuellen Stand und die bekannten Grenzen; die rund 180 Abschnitte „Neu in/Korrektur in“ und das Prüfprotokoll vom 31.10.2026 sind entfernt. Die ausführlichen Einzeltexte stehen in der Git-Historie von `status.md` (zuletzt vollständig in Commit `46268c8`, Version 2.3.96).

### 2.3.96 — 29.11.2026

- Die Tok/s-Anzeige einer History-Gruppe verwendet die Dauer des repräsentativen Runs statt der summierten Gruppendauer. Zuvor wurde die Rate bei Runs ohne eigene Generierungsdauer um ein Vielfaches zu niedrig angezeigt.

### 2.3.95 — 29.11.2026

- Adapter-Installation, Diensterkennung und Onboarding wurden aus `llmtop_metrics.py` in das neue Modul `llmtop_adapters.py` ausgelagert. Verhalten, CLI-Optionen und Dateiformate bleiben unverändert. `llmtop_adapters` importiert `llmtop_metrics`, nicht umgekehrt.

### 2.3.94 — 29.11.2026

- Die Ollama-Abfrage läuft in einem eigenen Thread. Ein langsamer oder nicht erreichbarer Ollama-Server verzögert CPU-, RAM-, GPU- und History-Aktualisierung nicht mehr. Gemessen mit einem auf 1,8 s verzögerten Ollama: erster History-Snapshot nach etwa 1,1 s statt 3,8 s.

### 2.3.93 — 08.11.2026

- Statuspunkte stehen in der Kopfzeile jetzt unterhalb der Ollama-Versionszeile.

### 2.3.92 — 08.11.2026

- Die separate Legende „aktiv / nicht aktiv“ unterhalb der Statuspunkte wurde entfernt.

### 2.3.91 — 08.11.2026

- Ollama, WebUI-Collector, Pi und Hermes werden in der Kopfzeile nebeneinander mit grünen beziehungsweise roten Statuspunkten angezeigt.

### 2.3.90 — 08.11.2026

- Hermes/custom-Runs zeigen den bekannten Modellnamen in Quelle und History an.

### 2.3.89 — 08.11.2026

- Hermes-Adapter wird nach erfolgreicher Validierung automatisch aktiviert; dadurch erscheinen Hermes-Runs nach dem Gateway-Neustart im Collector.

### 2.3.88 — 08.11.2026

- Hermes Agent über ein natives, dependency-freies Observer-Plugin integriert.
- Dedizierter Collector-Endpunkt, Lineage-Gruppierung, Subagent-/Auxiliary-/Wartungsläufe und datensparsame Zähler ergänzt.
- Lokale Hermes-Ausführung erhält die vorhandene Energie-Messung; Installation validiert den Adapter vor Aktivierung.

### 2.3.87 — 08.11.2026

- Open-WebUI-Compactions aus tatsächlichen Abschlussmarkern und gespeicherten Summary-Checkpoints werden erkannt und im Run genau einmal gezählt.
- Unvollständige oder fehlgeschlagene Compaction-Statusmeldungen werden ignoriert.

### 2.3.86 — 08.11.2026

- Die Prefill-Spaltenüberschrift lautet kompakt `PREF`.

### 2.3.85 — 08.11.2026

- Prefill und TTFT werden in der breiten aktuellen Run-/History-Tabelle als getrennte Spalten mit reinen Zeitwerten dargestellt.
- Zeitwerte wechseln bei längeren Messungen automatisch von Sekunden auf Minuten beziehungsweise Stunden.

### 2.3.84 — 08.11.2026

- Prefill-Dauer/-Rate und TTFT werden quellenübergreifend aus echten Provider- beziehungsweise Adapterwerten erfasst und dargestellt.
- Breite TUI, `--once` und History-Overlay zeigen die neuen Timingwerte.

### 2.3.83 — 08.11.2026

- Aktive WebUI-Dauern werden lokal und per sekündlichem Adapter-Update fortgeschrieben.
- Aktuelle Runs zeigt pro WebUI-Chat nur den neuesten relevanten Eintrag.
- Vorherige Kontextwerte werden collectorseitig auch nach Adapter-Neustarts aus der History ergänzt.
- Wechselnde Message-IDs innerhalb desselben WebUI-Chats erzeugen keine zusätzlichen Runs mehr.

### 2.3.82 — 08.11.2026

- Aktuelle Open-WebUI-Runs zeigen beim Start den letzten Kontextwert derselben Chat-/Session-ID und überschreiben ihn vor dem Stream mit neuen Werten.

### 2.3.81 — 08.11.2026

- Aktuelle Open-WebUI-Runs übernehmen vorhandene Session-Kontextzähler bereits vor dem Provider-Stream; der Start bleibt zunächst `n/a`.

### 2.3.80 — 08.11.2026

- WebUI-History-Gruppen summieren vorhandene Verbrauchswerte auch dann, wenn einzelne ältere Läufe noch keine Messung enthalten.

### 2.3.79 — 08.11.2026

- Das `o` für `setup` wird in der Fußzeile cyan hervorgehoben.

### 2.3.78 — 08.11.2026

- Taste `o` startet nach Bestätigung das Onboarding erneut; danach wird die TUI mit der neuen Konfiguration gestartet.

### 2.3.77 — 07.11.2026

- Breite des Session-Overlays und Diagramms auf eine moderate Größe begrenzt.

### 2.3.76 — 07.11.2026

- Session-Diagramm nutzt bei breiten Terminals zusätzliche Fensterbreite für weitere Runs; maximal vier Zeichen je Run bleiben erhalten.

### 2.3.75 — 07.11.2026

- Breite je Run im Session-Diagramm auf höchstens vier Zeichen reduziert.

### 2.3.74 — 07.11.2026

- Breite je Run im Session-Diagramm auf höchstens sechs Zeichen reduziert; bis zu 24 Runs erscheinen ohne Verdichtung.

### 2.3.73 — 07.11.2026

- Session-Overlay auf die frühere kompakte Breite zurückgesetzt; ein Run erhält im Diagramm höchstens zehn Zeichen.

### 2.3.72 — 07.11.2026

- Session-Diagramm und Overlay nutzen die verfügbare Fensterbreite; kurze Sessions werden entsprechend groß dargestellt.

### 2.3.71 — 07.11.2026

- Erläuternde Texte neben den `C`- und `M`-Markierungen entfernt.

### 2.3.70 — 07.11.2026

- Run-Nummern zentriert unter das Diagramm zurückgesetzt; Zeitzeile unter `C`-/`M`-Legenden verschoben.

### 2.3.69 — 07.11.2026

- Run-Nummern in die Mitte der Füllbalken verschoben; lange Sessions werden in nummerierte Zeitabschnitte verdichtet und die `C`-/`M`-Legenden folgen der Zeitzeile.

### 2.3.68 — 07.11.2026

- Linien aus dem Tokenchart entfernt; es bleibt ausschließlich die Füllfläche.

### 2.3.67 — 07.11.2026

- Datenpunkte aus dem Token-Stufendiagramm entfernt.

### 2.3.66 — 07.11.2026

- Session-Tokenchart als gefülltes Stufendiagramm umgesetzt; Kompaktierungsabfälle sind klarer sichtbar.

### 2.3.65 — 07.11.2026

- Tokenchart ohne Alt-/Neu-Beschriftung; die Run-Achse steht direkt über Kompaktions- und Modellmarkern.

### 2.3.64 — 07.11.2026

- Tokenchart mit präziserer lückenloser Linie, Modellwechsel-Markern `M` und Run-Nummern auf der unteren Achse erweitert.

### 2.3.63 — 07.11.2026

- Die Token-Diagrammlinie wird mit diagonalen und horizontalen Verbindungen gezeichnet.

### 2.3.62 — 07.11.2026

- Der Session-Tokenverlauf erscheint als fein aufgelöstes Diagramm mit Achse, Linie und Kompaktionsmarkern.

### 2.3.61 — 07.11.2026

- Der Session-Graph zeigt nur noch Tokens über die Zeit; Kompaktierungen sind als `C` erkennbar.

### 2.3.60 — 07.11.2026

- Session-Graphen zeigen Dauer, Tokens, Kontext und Kompaktierungen horizontal von links nach rechts.

### 2.3.59 — 07.11.2026

- Dauer, Tokens, Kontext und Kompaktierungen werden pro Lauf wieder in einer gemeinsamen Graphzeile dargestellt.

### 2.3.58 — 07.11.2026

- Session-Verläufe im Overlay auf größere relative Balken umgestellt und um Kontextwerte ergänzt.

### 2.3.57 — 07.11.2026

- Das Session-Metadatenoverlay zeigt kompakte chronologische Verläufe für Dauer, Tokens und Kompaktierungen.

### 2.3.56 — 07.11.2026

- History-Einträge öffnen mit `Enter` ein geordnetes, scrollbares Overlay mit Session- und Laufmetadaten.
- Gruppensteuerung über Leertaste sowie Pfeil links/rechts bleibt erhalten.

### 2.3.55 — 07.11.2026

- Die Wh-Spalte heißt jetzt `Verbrauch`; die Werte tragen die Einheit `Wh`.

### 2.3.54 — 07.11.2026

- History-Gruppen zeigen die aufsummierte Dauer aller enthaltenen Läufe.

### 2.3.53 — 07.11.2026

- Energie-Snapshots laufender instrumentierter Runs werden in die Live-Datei geschrieben.
- Die TUI aktualisiert Live- und History-Wh-Werte ohne Neustart.

### 2.3.52 — 07.11.2026

- History-Gruppen zeigen die Summe der Kompaktionszähler ihrer enthaltenen Läufe.

### 2.3.51 — 07.11.2026

- Energie-Sampler und Wh-Anzeige auf lokale Pi-Ollama-Runs erweitert.
- Pi-Gruppen summieren gemessene Wh-Werte; Cloud-Runs bleiben ohne Energieangabe.

### 2.3.50 — 07.11.2026

- Die Dauerspalte zeigt Laufzeiten als Minuten und bei langen Runs als Stunden, z. B. `12m 04s` oder `2h 07m`.

### 2.3.49 — 07.11.2026

- Pi meldet erfolgreiche automatische und manuelle Compactions pro Run.
- Open WebUI übernimmt Compaction-Events und neue Summary-Checkpoints pro Run.
- Aktuelle Runs und History zeigen die Anzahl in der Spalte `Komp.`.

### 2.3.48 — 07.11.2026

- Die Tokenspalte zeigt Kontextwerte platzsparend als `16.7/32.8k` mit nur einem `k`.

### 2.3.47 — 07.11.2026

- Kontextverbrauch und Kontextlimit stehen in Aktuelle Runs und History gemeinsam in der Tokenspalte.
- Der Kontextbalken zeigt den Prozentwert ohne separates Limit direkt neben dem Balken.

### 2.3.46 — 07.11.2026

- Aktuelle Runs werden unabhängig von der History-Sortierung nach unveränderlicher Startzeit angeordnet.
- Ein Run behält beim laufenden Aktualisieren und beim Abschluss seine Position.

### 2.3.45 — 07.11.2026

- Run-Zeilen unter „Aktuelle Runs“ werden cyan dargestellt.
- Gruppenüberschriften erscheinen grau und unterstrichen; Kontext und Tok/s behalten ihre dynamischen Farben.

### 2.3.44 — 07.11.2026

- Interaktives Erststart-Onboarding mit automatischer lokaler, Docker- und
  begrenzter LAN-Erkennung ergänzt.
- Open-WebUI-Installation ohne zwingendes Docker-Gateway ermöglicht.
- Konfiguration, API-Key-Abfrage und Collector-Adresse sicher im privaten
  Zustandsverzeichnis gespeichert.

### 2.3.43 — 05.11.2026

- Lokalen Collector im TUI-Betrieb automatisch starten.
- Pi-Adapter und private Collector-Daten unabhängig von Ollama und Open WebUI
  einrichten; bei fehlendem Token wird ein zufälliges lokales Token erzeugt.

### 2.3.42 — 05.11.2026

- Die interne GPU1-/APU-Powerzeile wird bei vorhandener CPU-Power nicht
  doppelt dargestellt; andere GPU-Powerwerte bleiben sichtbar.

### 2.3.41 — 05.11.2026

- Der Pi-Adapter liest den Session-Kontext unmittelbar vor dem Abschluss
  erneut, damit die History den letzten Live-Stand übernimmt.

### 2.3.40 — 05.11.2026

- Fehlende GPU1-Power wird als gedimmtes `n/a` angezeigt.
- Andere GPU-Powerwerte werden bei verfügbarer Quelle weiterhin dargestellt.

### 2.3.39 — 05.11.2026

- Lokale AMD-APU-Power von GPU1 wird als CPU-Powerquelle vor CPU-hwmon,
  TCC und RAPL verwendet.
- GPU1-Power wird in der TUI gedimmt dargestellt; direkte RAPL-Abfrage bleibt
  die letzte CPU-Power-Instanz.

### 2.3.38 — 05.11.2026

- Pi/OpenAI-Codex-Tok/s verwendet die gemessene Dauer der jeweiligen Provider-Antwort statt der gesamten Agentenlaufzeit.
- `total_duration_s` bleibt als separate Agentenlaufzeit erhalten.

### 2.3.37 — 05.11.2026

- Open-WebUI-Tool-Loops verwenden für den Kontext die Einzelaufruf-Token statt kumulierter `input_tokens`/`output_tokens`.
- Regressionstest für die korrigierte Usage-Feldauswahl ergänzt.

### 2.3.36 — 05.11.2026

- Open-WebUI-Runs werden im lokalen Collector zwischen Start und Abschluss energetisch gemessen.
- Verwaiste WebUI-Energiesampler werden nach dem Run-TTL beendet; ältere Runs bleiben ohne nachträgliche Schätzung.

### 2.3.35 — 05.11.2026

- Wh-Spalte für Open-WebUI-Runs in Aktuelle Runs und History ergänzt.
- Gruppenzeilen summieren die Wh-Werte der enthaltenen Open-WebUI-Runs.
- Andere Quellen bleiben in der ersten Anzeige ohne Energiewert.

### 2.3.34 — 05.11.2026

- Optionalen CPU-RAPL-Zugriff für direkte Runs über vorhandene nicht-interaktive sudo-Anmeldung ergänzt.
- Der privilegierte RAPL-Helper kann kumulative Energiezähler für Run-Messungen liefern.

### 2.3.33 — 05.11.2026

- Komponentenenergie für direkte lokale `--chat`-/`--generate`-Runs ergänzt.
- RAPL-Zähler sowie AMD-sysfs- und NVIDIA-Leistungsintegration als getrennte Quellen gespeichert.
- Benchmarkkennzahlen pro Ausgabe- und Gesamttoken ergänzt; keine Steckdosenmessung.

### 2.3.32 — 05.11.2026

- System-Snapshot-History im TUI-Modus auf höchstens einen Schreibvorgang je fünf Sekunden gedrosselt.
- Stabile sysfs-/PCI-/hwmon-GPU-Metadaten zwischen Samples gecacht.
- Wiederkehrende Debugmeldungen gedrosselt und Logdateien auf 1 MiB mit drei Rotationen begrenzt.
- Unbenutzte Imports und dynamische CLI-Imports bereinigt.

### 2.3.31 — 05.11.2026

- Standard-Logging mit `--debug` und optionalem `--log-file` ergänzt.
- TUI-Debugmeldungen werden ohne direkte Terminalausgabe in die lokale Zustandsdatei geschrieben.
- Technische Diagnosepunkte für Ollama, GPU-Quellen, JSONL-Speicherung, Collector und RAPL ergänzt.

### 2.3.30 — 03.11.2026

- Die zusätzliche Breite eingerückter Zeitfelder wird auch bei der gemeinsamen
  Tabellenberechnung berücksichtigt; Uhrzeiten werden nicht mehr abgeschnitten.

### 2.3.29 — 03.11.2026

- Zeitfeld aufgeklappter History-Unterzeilen innerhalb der eigenen Spalte um
  zwei Zeichen eingerückt, ohne die übrigen Spaltenabstände zu verändern.

### 2.3.28 — 03.11.2026

- Zwischenräume der History-Spalten erhalten bei der aktiven Zeile ebenfalls
  den Cursorhintergrund; die Hervorhebung ist dadurch durchgehend.

### 2.3.27 — 03.11.2026

- Die aktive History-Cursorzeile wird wieder durchgehend hervorgehoben; der
  Kontext bleibt dabei statusgrau und wechselt nicht in eine Live-Auslastungsfarbe.

### 2.3.26 — 03.11.2026

- History-Kontext vollständig grau gezeichnet, auch bei aktiver Cursorzeile.
- Dokumentation und Farbbeschreibung auf die aktuelle Aktivierungstaste `x`/`X`
  sowie die vier Auslastungsfarbstufen abgeglichen.

### 2.3.25 — 03.11.2026

- Balkenklammern sind außerhalb der History cyan und normal dargestellt; der
  Kontext in der History bleibt vollständig grau.

### 2.3.24 — 03.11.2026

- Klammern aller Auslastungs-, Kontext- und Modellbalken grün und normal statt
  statusabhängig oder fett dargestellt.

### 2.3.23 — 03.11.2026

- Die helle mittlere Balkenstufe verwendet nun ein dezentes Amber (Farbwert
  214) statt des zu hellen Orange-Tons.

### 2.3.22 — 03.11.2026

- Auslastungsbalken verwenden vier Stufen: Grün unter 30 %, Hell-Orange von
  30 bis 59 %, Orange von 60 bis 90 % und Rot über 90 %.

### 2.3.21 — 03.11.2026

- Auslastungsbalken verwenden Grün unter 40 %, Gelb/Orange von 40 bis unter
  80 % und Rot ab 80 %, damit die mittlere Farbstufe sichtbarer ist.

### 2.3.20 — 03.11.2026

- TCC-D-Bus vor dem optionalen sudo-RAPL-Helper priorisiert, wenn der Dienst gültige CPU-Powerwerte liefert.

### 2.3.19 — 03.11.2026

- CPU-hwmon vor den optionalen sudo-RAPL-Helper in die Fallback-Reihenfolge eingeordnet.

### 2.3.18 — 03.11.2026

- CPU-Power-Quellen im Help-Overlay kompakt gekürzt, damit die Messquelle nicht überläuft oder unvollständig erscheint.

### 2.3.17 — 03.11.2026

- WebUI-Quellenzeile im Help-Overlay auf Label und Status verkürzt, damit sie nicht überläuft.

### 2.3.16 — 03.11.2026

- Help-Overlay um Open-WebUI-Collector und Pi-Adapter als aktuelle Datenquellen erweitert.

### 2.3.15 — 03.11.2026

- Bedienungseinträge im Help-Overlay sinnvoll sortiert und mit verständlicheren Aktionen beschrieben.

### 2.3.14 — 03.11.2026

- Jeder Bedienungseintrag steht im Help-Overlay in einer eigenen Schlüssel-/Aktionszeile.

### 2.3.13 — 03.11.2026

- Help-Bedienung und Sensorquellen auf feste Schlüssel-/Wertspalten umgestellt, damit die Abstände auch bei 40 Spalten stimmen.

### 2.3.12 — 03.11.2026

- Help-Bedienungstabelle auf die verfügbare Terminalbreite verdichtet; Slash-Schreibweise sowie Pfeil-, `Pos1`- und `Ende`-Einträge bleiben lesbar.

### 2.3.11 — 03.11.2026

- Tastenangaben im Help-Overlay ohne Leerzeichen um `/` formatiert und auf die Terminalbreite abgestimmt.
- Pfeilnavigation sowie separate `Pos1`-/`Ende`-Einträge sichtbar gehalten; Enter/Space bleibt aus der Übersicht entfernt.

### 2.3.10 — 03.11.2026

- Bedienung im Help-Overlay mit getrennten Tastenangaben (`/`), vollständigen Pfeiltasten sowie separaten `Pos1`-/`Ende`-Zeilen überarbeitet.
- Enter/Space aus der Bedienungsübersicht entfernt; `Gruppe auf/zu` steht hinter den Pfeiltasten.

### 2.3.09 — 03.11.2026

- Bedienung im Help-Overlay tabellarischer mit ausgerichteten Tasten-/Aktionsblöcken dargestellt.
- Rahmen-Seiten und Ecken des Help-Overlays werden durchgehend cyan gezeichnet.

### 2.3.08 — 03.11.2026

- Help-Overlay optisch mit Titelrahmen, Bedienungs- und Sensorquellenbereichen sowie ausgerichteten Quellwerten neu gestaltet.

### 2.3.07 — 03.11.2026

- Help-Seite in Bedienungs- und Sensorquellenübersicht neu strukturiert.
- Aktuelle CPU-Power-, CPU-Temperatur-, GPU-, RAM- und Ollama-Quellen werden im Help-Overlay angezeigt.
- `h`/`H` wird in der Fußzeile ausdrücklich als Help-Taste ausgewiesen.

### 2.3.06 — 03.11.2026

- Die Tastenbuchstaben der Fußzeile werden wie die Steuersymbole cyan dargestellt.

### 2.3.05 — 03.11.2026

- `c`/`C` verlangt vor dem atomaren Leeren der Run-History die Bestätigung `j`/`y`; Standardantwort `N` bricht sicher ab.

### 2.3.04 — 03.11.2026

- TUI-Hinweis `x: sudo aktivieren` sowie Fußzeile `x sudo` ergänzt.
- Die Aktivierung des privilegierten RAPL-Lesers von `p` auf `x` umgestellt.

### 2.3.3 — 03.11.2026

- CPU-Power-Balken ohne Leistungsgrenze verwenden eine reine 65-W-Darstellungsskala; die Anzeige erfindet weiterhin keinen Prozentwert oder Leistungsgrenzwert.

### 2.3.2 — 03.11.2026

- CPU-Power vor dem Balken auf `Power` verkürzt.
- Balken und Wert verwenden bei echter Leistungsgrenze dynamische Grün-/Gelb-/Rot-Farben; gültige Werte ohne Grenze werden grün hervorgehoben.

### 2.3.1 — 03.11.2026

- CPU-Power-Wert und Balken werden im TUI auch ohne Leistungsgrenze farbig hervorgehoben; eine künstliche Prozentgrenze bleibt deaktiviert.

### 2.3.0 — 03.11.2026

- TUI-Taste `p`/`P` aktiviert nach sichtbarer `sudo -v`-Bestätigung einen begrenzten, nur lesenden RAPL-Helper.
- CPU-Power kann dadurch während einer laufenden Sitzung ohne llmtop-Neustart aus root-lesbaren RAPL-Zählern berechnet werden.
- Der Helper verwendet eine feste Argumentliste, JSONL über stdout und wird beim Beenden der TUI beendet.

### 2.2.37 — 03.11.2026

- CPU-Package-Power über dynamische powercap-/RAPL-Zonen mit Zählerüberlaufbehandlung ergänzt.
- CPU-nahe hwmon-Leistungsquellen werden von GPU-hwmon getrennt; TUXEDO Control Center ist ein optionaler, rein lesender D-Bus-Fallback.
- CPU-Power wird in `--once`, TUI und System-Snapshots mit Quelle und echter Leistungsgrenze angezeigt.

### 2.2.36 — 03.11.2026

- cgroup-Mounts werden dynamisch aus `/proc/self/mountinfo` und `/proc/self/cgroup` ermittelt.
- Zusätzliche generische GT-/Busy-sysfs-Fallbacks für Intel-GPUs ergänzt; fehlende Kernelzähler bleiben `n/a`.

### 2.2.35 — 03.11.2026

- Integrierte Radeon-Zusatzbezeichnungen werden aus dem CPU-Modellnamen entfernt; angezeigt wird nur der CPU-Name.

### 2.2.34 — 03.11.2026

- Die Load-Anzeige wurde aus der CPU-Modellzeile entfernt; sichtbar bleiben Modellname und nutzbare Kernanzahl.

### 2.2.33 — 03.11.2026

- CPU-Modellnamen aus `/proc/cpuinfo` werden neben der nutzbaren Kernanzahl angezeigt.

### 2.2.32 — 03.11.2026

- DRM-GPUs verwenden den Modellnamen aus `product_name` oder der lokalen PCI-ID-Datenbank statt der technischen `cardN`-Bezeichnung.

### 2.2.31 — 03.11.2026

- Mehrere GPUs werden in TUI und `--once` durch sichtbare Trennzeilen klar voneinander getrennt.

### 2.2.30 — 03.11.2026

- GPU-Power ohne gemeldete Leistungsgrenze erhält wieder eine grafische Darstellungsskala; der Wattwert bleibt der primäre Textwert.

### 2.2.29 — 03.11.2026

- GPU-Power ohne gemeldete Leistungsgrenze zeigt den gemessenen Wattwert nun im primären Wertefeld statt nur in der grauen Detailspalte.

### 2.2.28 — 03.11.2026

- Herstellerübergreifende Sensor-Fallbacks für gemischte AMD-/NVIDIA-Systeme, Intel i915/xe, generische Thermal-Zones und cgroup-RAM-Limits ergänzt.
- DRM-GPUs werden exakt erkannt, über PCI-Bus-IDs zusammengeführt und auch bei fehlender Einzelmetrik angezeigt.
- Power-Prozentwerte werden nur noch mit tatsächlich gemeldeter Leistungsgrenze berechnet.

### 2.2.27 — 02.11.2026

- Fußzeilentext auf Kleinbuchstaben und gedimmtes Grau umgestellt; Steuersymbole bleiben Cyan. Den mittigen Schriftzug „LLM Terminal Monitor“ aus dem Kopfbereich entfernt.

### 2.2.26 — 02.11.2026

- Statuszeile zeigt `▴▾ Return` statt `Enter ▴/▾`; die Einträge sind etwas weiter getrennt.

### 2.2.25 — 02.11.2026

- Run-History von 100 auf bis zu 500 abgeschlossene Einträge erweitert.
- Statuszeile auf `q quit`, `r reload`, `c clear`, `Enter ▴/▾` und Cursorsteuerung korrigiert.

### 2.2.24 — 02.11.2026

- Die Breitenberechnung der Quellen-Spalte berücksichtigt nun auch den zweistelligen Aufklappmarker der Gruppenzeile.

### 2.2.23 — 02.11.2026

- Die Quellen-Spalte wird bei knapper Tabellenbreite zuletzt gekürzt und erhält dadurch möglichst die vollständige Gruppenkennung.

### 2.2.22 — 02.11.2026

- Der erste ID-Block der Gruppenkennung wird vollständig bis zum ersten Bindestrich angezeigt.

### 2.2.21 — 02.11.2026

- Gruppenzeilen zeigen bei Pi-Session- und Open-WebUI-Chat-IDs nur den ersten ID-Block ohne die Präfixe „Session“ beziehungsweise „Chat“.

### 2.2.20 — 02.11.2026

- History-Gruppenzeilen werden wieder gedimmt grau dargestellt, ohne Fettdarstellung.

### 2.2.19 — 02.11.2026

- History-Gruppen verwenden ausschließlich den neuesten abgeschlossenen Run. Ältere Tokens, Kontexte, Dauern und Statuswerte werden nicht mehr summiert oder übernommen; fehlende Werte werden nur aus demselben Run eindeutig abgeleitet.

### 2.2.18 — 02.11.2026

- Fettdarstellung der grauen Gruppenzeilen und des schwarzen Cursortexts entfernt, damit Terminals beide Farben nicht ungewollt aufhellen.

### 2.2.17 — 02.11.2026

- Gruppenzeilen der History auf helles Grau umgestellt und Cursor mit schwarzer Schrift auf cyanfarbenem Hintergrund kontrastreicher dargestellt.

### 2.2.16 — 02.11.2026

- Einrückung der Quellen-Unterzeilen um den Aufklappmarker korrigiert; der Quelltext beginnt jetzt sichtbar zwei Spalten hinter der Gruppenquelle.

### 2.2.15 — 02.11.2026

- Quellenfeld einzelner Runs in aufgeklappten History-Gruppen eingerückt, ohne die übrigen Spalten zu verschieben.

### 2.2.14 — 02.11.2026

- TUI-Taste `c`/`C` zum atomaren Leeren der Run-History ergänzt; Cursor- und Gruppenzustand werden dabei zurückgesetzt.

### 2.2.13 — 02.11.2026

- Pi-Session-ID beim Session-Start im Adapter zwischengespeichert und an alle Collector-Runs weitergegeben.
- Aggregierte Gruppenwerte und aufklappbare Einzelruns für Pi-Sessions durch Regressionstests abgesichert.

### 2.2.12 — 02.11.2026

- Open-WebUI-History chatweise statt browser-sessionweit gruppiert.
- Gruppenzeilen auf vollständige Tabellenwerte mit summierten Token-, Kontext- und Dauerwerten sowie berechneter Gesamtrate umgestellt.

### 2.2.11 — 02.11.2026

- Pi-Session-IDs werden zusätzlich aus Session-Header oder Sessiondatei ermittelt, damit neue Pi-Runs auch bei älteren Laufzeitobjekten quellenintern gruppiert werden.

### 2.2.10 — 02.11.2026

- Run-History quellengetrennt nach Session-, Chat- oder Message-ID gruppiert und standardmäßig eingeklappt.
- Cursor-Navigation, Enter/Leertaste sowie Links/Rechts zum Auf- und Zuklappen ergänzt; aufgeklappte Gruppen behalten alle Einzelruns und die bestehende Sortierung.

### 2.2.9 — 02.11.2026

- Optionale `session_id`, `chat_id` und `message_id` in Schema-2-Runs aufgenommen.
- Pi-Session-IDs und Open-WebUI-Metadaten an Live- und History-Runs weitergegeben; aktuelle Runs nach vorhandener Identität gruppiert.

### 2.2.8 — 01.11.2026

- Kontextanzeige in aktuellen Runs und History auf Balken, Prozentwert und Kontextlimit in dieser Reihenfolge umgestellt.

### 2.2.7 — 01.11.2026

- Pi-Adapter-Status in die Kopfzeile integriert; die Autoren- und Python-Standardbibliothekszeile entfernt.

### 2.2.6 — 01.11.2026

- Geladene Modelle verwenden eine gemeinsame Metadaten-Startspalte und feste Spalten für Parametergröße, Quantisierung, Kontext und Runner.

### 2.2.5 — 01.11.2026

- Prozentwerte in aktuellen Runs und History rechtsbündig auf vier Zeichen ausgerichtet, damit die Kontextbalken unabhängig von ihrer Stellenzahl fluchten.

### 2.2.4 — 01.11.2026

- Kontextspalten auf Prozent, Balken und maximales Kontextlimit reduziert.

### 2.2.3 — 01.11.2026

- Tokenstände aktiver Runs gegen unvollständige Provider-Zwischenmeldungen mit `0` abgesichert.

### 2.2.2 — 01.11.2026

- Aktuelle Runs und History auf dieselbe dynamische Spaltenberechnung abgeglichen.

### 2.2.1 — 01.11.2026

- Breiten der sichtbaren Run-Spalten dynamisch aus Überschrift und Inhalt berechnet; die History berücksichtigt die gesamte Liste.

### 2.2.0 — 01.11.2026

- Live-Run-Tabelle an die History-Überschriften und Spaltenpositionen angeglichen.
- Tok/s in der eigenen Spalte positioniert und den Live-Kontextbalken ausschließlich in der Kontextspalte farbig dargestellt.

### 2.1.20 — 01.11.2026

- Kontextspalte in History und aktuellen Runs als Prozent, Balken und Verbrauch/Limit vereinheitlicht.
- Zusätzliche Live-Kontextzeile entfernt; der Balken erscheint ausschließlich in der Tabellenspalte.

### 2.1.19 — 01.11.2026

- Zusätzliche Kontextzeile mit Fortschrittsbalken unter aktuellen Runs ergänzt.

### 2.1.18 — 01.11.2026

- Kontextspalte in aktueller Run- und History-Tabelle ab 80 Terminalspalten wieder aktiviert.

### 2.1.17 — 01.11.2026

- Aktuelle Runs an die History-Spalten und Werte für eine homogene Darstellung angeglichen.

### 2.1.16 — 01.11.2026

- Modell-Speichergrößen auf `MiB / MiB` mit einmaliger Einheit umgestellt.

### 2.1.15 — 01.11.2026

- Modell-Speichergrößen auf das kompakte Format `GiB / GiB` reduziert.

### 2.1.14 — 01.11.2026

- Modell-Prozentwert auf das System-/GPU-Sensorraster ausgerichtet.
- Zweiten CPU/RAM-Prozentwert entfernt und graue Auslastungsdarstellung beibehalten.

### 2.1.13 — 01.11.2026

- TUI-Reihenfolge auf System, GPU, geladene Modelle, aktuelle Runs und History umgestellt.
- Platzberechnung gegen Überlappungen zwischen den Bereichen angepasst.

### 2.1.12 — 01.11.2026

- Tok/s und Laufalter in Run-Zeilen rechtsbündig und kollisionsfrei dargestellt.
- `0,0 Tok/s` neutral grau dargestellt.

### 2.1.11 — 01.11.2026

- Kontextverbrauch aktiver Runs in der kompakten TUI-Ansicht sichtbar gemacht.

### 2.1.10 — 01.11.2026

- Pi-Session-Kontext über `sessionManager` gelesen und während aktiver Runs regelmäßig aktualisiert.

### 2.1.9 — 01.11.2026

- Bekannte Pi-Provider-Usage während aktiver Streams höchstens einmal pro Sekunde an den Collector übertragen.
- Kontext und Tok/s bereits vor `agent_settled` aktualisiert.

### 2.1.8 — 01.11.2026

- Bereits gespeicherte Doppelmeldungen mit identischen Open-WebUI-Metriken in der History dedupliziert.

### 2.1.7 — 01.11.2026

- Veraltete globale `otop_run_metrics`-Adapter beim Open-WebUI-Setup deaktiviert, um doppelte Runs zu verhindern.

### 2.1.6 — 01.11.2026

- Pi-Adapter überträgt Cache-Input, Kontextlimit, Gesamtdauer und Ausgaberate.
- Ollama-Pi-Runs zeigen Tok/s und Dauer; ChatGPT-Pi-Runs Kontextgröße, Prozent und Tok/s.

### 2.1.5 — 01.11.2026

- Pi-Modell- und Tool-Folgeturns je bearbeiteter Anfrage zu einem Live-Run zusammengefasst.
- Run-History schreibt nur den finalen `agent_settled`-Abschluss der sichtbaren Antwort.

### 2.1.4 — 01.11.2026

- Finale Pi- und Open-WebUI-Live-Runs nach zehn Sekunden atomar aus `run.jsonl` entfernen, bei unveränderter begrenzter Run-History.
- Aktive Runs und frische Ergebnisse quellenneutral in gleichartigen Pi-/Open-WebUI-Blöcken darstellen.

### 2.1.3 — 01.11.2026

- Letzte Pi- und WebUI-Abschlüsse auch neben neuen aktiven Runs behalten und Pi in der Live-Anzeige priorisieren.

### 2.1.2 — 01.11.2026

- Quellenseparate Pi- und Open-WebUI-Collector-Pfade sowie letzte Live-Abschlüsse je Quelle ergänzt.
- Quelle in Kompaktansicht und schmaler History priorisiert; alte aktive Open-WebUI-Filter werden automatisch aktualisiert.

### 2.1.1 — 01.11.2026

- Pi-Adapter beim normalen TUI-Start automatisch global aktualisieren und private Collector-Laufzeitdaten bereitstellen.

### 2.1.0 — 01.11.2026

- Optionalen globalen Pi-Adapter für lokale und Cloud-Provider ergänzt.
- Quelle und Provider in Live-Runs, `--once` und History ergänzt; aktuelle Runs sind nicht mehr auf drei Einträge begrenzt und separat scrollbar.
- Open-WebUI-Adapter auf providerneutrale Erfassung erweitert.

### 2.0.7 — 01.11.2026

- Intervallanzeige samt `-/+`-Legende rechtsbündig in der unteren Statusleiste
  angeordnet.

### 2.0.6 — 01.11.2026

- „LLM Terminal Monitor“ unabhängig von der Terminalbreite horizontal mittig
  in der ersten Kopfzeile positioniert.

### 2.0.5 — 01.11.2026

- Kopf-Logo als kompaktes Terminalfenster mit Prompt, Aktivitätspixel und
  LLM-Kennung gestaltet.

### 2.0.4 — 01.11.2026

- Pixel-Logo auf acht Zeichen Breite erweitert, damit es im Terminalraster
  optisch quadratisch ist.
- Zwei freie Spalten zwischen Logo und Kopftext ergänzt.

### 2.0.3 — 01.11.2026

- Quadratisches Pixel-Logo für den vierzeiligen TUI-Kopf gestaltet.
- Eine Leerzeile trennt den Kopf von den Messwerten; die Ollama-Version steht
  direkt hinter dem Namen.

### 2.0.2 — 01.11.2026

- TUI-Kopfbereich als vierzeilige Produktidentität mit Pixel-Icon, Version,
  Ollama- und Open-WebUI-Collector-Status sowie Autor, Technik und Intervall
  gestaltet.
- Kompaktansicht priorisiert bei 40×18 den neuen Kopf und die Kernwerte; VRAM
  und Leistung werden dort ausgeblendet.

### 2.0.1 — 01.11.2026

- TUI-Start prüft den global aktiven Open-WebUI-Filter `llmtop_run_metrics`
  asynchron und installiert ihn bei Fehlen oder Deaktivierung automatisch.
- Ohne lokale Zugangsdaten, bei API-Fehlern sowie in `--once`- und Skriptmodi
  bleibt die Adapter-Konfiguration unverändert.

### 2.0.0 — 01.11.2026

- Projekt hart von **otop** zu **llmtop** umbenannt: Startdatei, Module,
  Tests, Open-WebUI-Adapter, Konfigurationspräfix und State-Pfad migriert.
- `OTOP_*` und `$XDG_STATE_HOME/otop/` werden nicht mehr gelesen.
- Neues Pixel-Icon in TUI-Kopfzeile und `--once` ergänzt.
- Open-WebUI-Filter-ID lautet nun `llmtop_run_metrics` und wird separat neu
  installiert.

### 1.10.12 — 01.11.2026

- Verbindungsnamen Ollama und Open-WebUI Collector gedimmt grau dargestellt.
- Redundanten Ollama-Abschnitt und seine Collector-Zeile entfernt.

### 1.10.11 — 01.11.2026

- Collector als „Open-WebUI Collector“ bezeichnet.
- Verbindungsnamen Cyan sowie aktive/inaktive Stati Grün/Rot dargestellt.

### 1.10.10 — 01.11.2026

- Kopfzeile um Ollama- und Collector-Verbindungsstatus erweitert.
- TUI-Standardintervall auf 0,5 s und Untergrenze auf 0,2 s reduziert.

### 1.10.9 — 01.11.2026

- Bereichslinien bis zum linken Rand gezogen und Inhalte um ein Zeichen
  eingerückt.
- Tabulatorposition zwischen Modellname und Metadaten von 24 auf 16 verkürzt.

### 1.10.8 — 01.11.2026

- Tok/s-Farben ohne Fettdruck dargestellt.

### 1.10.7 — 01.11.2026

- Nur VRAM-Prozent farbig, `/RAM%` und Größen gedimmt grau dargestellt.
- Tok/s aktueller Runs farbig bewertet: rot unter 10, gelb unter 50, grün ab 50.

### 1.10.6 — 01.11.2026

- Modell-VRAM/RAM nach Sensorraster formatiert: Prozentwerte `%/%` nach dem
  Balken, danach gedimmte VRAM-/RAM-Größen in GiB.

### 1.10.5 — 01.11.2026

- Kontextanzeige an CPU-/GPU-Raster angepasst: Prozentwert rechtsbündig nach
  dem Balken, gedimmter Verbrauch danach.

### 1.10.4 — 01.11.2026

- Kontextanzeige aktueller Runs ordnet Prozent vor Verbrauch und Limit an.
- Bereichsüberschriften eingerückt und mit Linien vor sowie nach dem Titel
  dargestellt.

### 1.10.3 — 01.11.2026

- Modellnamen grau und unterstrichen dargestellt.
- Aktuelle Run-Zeilen per Tabulator für Quelle, Modell, Status und Metriken
  ausgerichtet.

### 1.10.2 — 01.11.2026

- Modellnamen wieder Cyan und unterstrichen dargestellt.
- Modellinformationen folgen ab fester Tabulatorposition mit gleichmäßigen
  Abständen.

### 1.10.1 — 01.11.2026

- Kontextlabel vor dem Balken in Cyan statt Dunkelgrün dargestellt.
- Projektregel auf Patch-Sprünge für normale Änderungen umgestellt.

### 1.10.0 — 01.11.2026

- Modell-Speicheranzeige in „VRAM/RAM“ umbenannt und Werte entsprechend
  beschriftet.
- Modellnamen hellgrün sowie Kontextlabel vor dem Balken dunkelgrün dargestellt.

### 1.9.0 — 01.11.2026

- Letzten abgeschlossenen Run weiterhin im Bereich „Aktuelle Runs“ anzeigen,
  bis ein neuer Run startet.
- Finale Metriken ergänzen zuvor erfasste Run-Daten vor Live-Anzeige und
  History-Persistierung.

### 1.8.8 — 01.11.2026

- TUI-Abbruch beim Anzeigen von History-Token behoben; `total_tokens` wird im
  ausgelagerten curses-Modul korrekt importiert und getestet.

### 1.8.7 — 01.11.2026

- TUI-Abbruch bei geladenen Modellen behoben; `datetime` für die Unload-Anzeige
  wird im ausgelagerten curses-Modul korrekt importiert.

### 1.8.6 — 01.11.2026

- TUI-Abbruch beim Formatieren vorhandener Run-History behoben; das ausgelagerte
  curses-Modul importiert `_parse_time` wieder korrekt.

### 1.8.5 — 01.11.2026

- `llmtop.py` auf Programmeinstieg, CLI und Snapshot-Orchestrierung reduziert.
- Datenerfassung in `llmtop_sources.py`, Run-Metriken, History und Collector in
  `llmtop_metrics.py` sowie curses-Rendering und Hintergrundsampler in
  `llmtop_tui.py` getrennt.
- Langsame Erfassung läuft außerhalb des curses-Hauptthreads; die bestehende
  Schema-2-Quelle `pi` ist für einen späteren optionalen Pi-Adapter getestet.

### 1.8.4 — 31.10.2026

- Unterstreichung der aktiven Sortierspalte auf die Textlänge begrenzt.
- Leere Zeile zwischen History-Tabelle und Statusleiste ergänzt; kompakte
  40×18-Ansicht dafür ohne Informationsverlust verdichtet.

### 1.8.3 — 31.10.2026

- Kontextzelle auf Prozentwert vor Verbrauch/Limit umgestellt.
- Redundante Sortieranzeige aus der History-Überschrift entfernt; aktiver
  Spaltenkopf wird unterstrichen und behält den Richtungspfeil.

### 1.8.2 — 31.10.2026

- Kontextsortierung verwendet den tatsächlichen prozentualen Verbrauch statt
  der absoluten Tokengröße; fehlende Limits folgen zuletzt.
- Aktive Sortierspalte im Tabellenkopf mit `▾` beziehungsweise `▴` markiert.

### 1.8.1 — 31.10.2026

- TUI-Abbruch auf Python-curses-Varianten ohne `KEY_TAB` behoben. Die
  portable Tab-Taste (Code `9`) steuert die History-Sortierspalte.

### 1.8.0 — 31.10.2026

- Run-History als scrollbare, sortierbare TUI-Tabelle für bis zu 100 finale
  Einträge ergänzt.
- Sortierung nach Abschlusszeit, Quelle, Modell, Status, Tokens,
  Kontextverbrauch, Ausgabe-Rate und Dauer; fehlende Werte folgen zuletzt.
- Kontextspalte zeigt Verbrauch, Limit und Prozentwert. JSONL bleibt für diese
  begrenzte Datenmenge die Datenquelle; keine Datenbank erforderlich.

### 1.7.4 — 31.10.2026

- Wiederholte Open-WebUI-`request`-Filteraufrufe mit derselben Nachrichten-
  Identität werden als ein aktiver Run behandelt.
- Tool- und Fortsetzungsrunden erzeugen dadurch keine zusätzlichen Einträge
  unter „Aktuelle Runs“; echte parallele Nachrichten bleiben getrennt.

### 1.7.3 — 31.10.2026

- Verwaiste Live-Runs werden nach 90 Sekunden ohne Lebenszeichen aus
  `run.jsonl` entfernt und nicht angezeigt.
- Lange Open-WebUI-Streams senden regelmäßig Lebenszeichen, auch wenn der
  Provider noch keine Tokenwerte liefert.
- Parallele JSONL-Updates im Collector werden synchronisiert.
- Run-Zuordnung des Open-WebUI-Adapters spekuliert bei widersprüchlichen
  Identitäten nicht mehr auf einen anderen parallelen Run.

### 1.7.2 — 31.10.2026

- Run-History zeigt bis zu zehn abgeschlossene Runs in `--once` und TUI.
- History-Zeilen werden im großen TUI-Layout reserviert, damit Modellkarten
  und Fußzeile nicht überzeichnet werden.
- Open-WebUI-Adapter beendet Runs nicht mehr fälschlich beim normalen
  Request-/Stream-Lebenszyklus als `cancelled`; echte Abbrüche bleiben möglich.

### 1.7.1 — 31.10.2026

- TUI bei 40×18 auf eine kompakte, überlappungsfreie Darstellung umgestellt;
  unvollständige Modellkarten werden nicht mehr von History-Zeilen überschrieben.
- Kopfzeile bei schmalen Terminalbreiten gezielt verdichtet statt mit der
  Intervallanzeige zu kollidieren.
- `--once` ordnet RAM direkt bei CPU ein und gibt danach GPU, Ollama und
  History aus.
- README und Status auf die maßgebliche Version 1.7.1 synchronisiert.

### 1.7.0 — 31.10.2026

- Kontextverbrauch instrumentierter Runs aus Prompt- und Ausgabetoken als Balken dargestellt.
- Kontextlimit aus Run-Request (`options.num_ctx`) und optionalen Schema-2-Feldern historisiert.
- Fehlende Limits werden bei passendem Modell aus Ollamas `/api/ps` (`context_length`) ergänzt und in der Run-History nachgetragen.
- Kontextmetrik bleibt datensparsam und verwendet keine Prompt- oder Antwortinhalte.

### 1.6.1 — 31.10.2026

- Open-WebUI-Adapterinstallation über die Admin-API ergänzt.
- API-Valves korrekt als direkter Request-Body übertragen; bestehende Aktivierungs-
  und Globalzustände bleiben bei Updates erhalten.
- Alte Einzelrun- und Kontextanzeige-Hilfen entfernt; Filter instrumentiert nur
  noch eindeutig als Ollama erkannte Provider.

### 1.6.0 — 31.10.2026

- Open-WebUI-Filteradapter für datensparsame Ollama-Runmetriken ergänzt.
- Collector-Bind-Adresse und Port für private Docker-Netze konfigurierbar gemacht;
  sicherer Loopback-Default bleibt erhalten.
- Token-geschützten lokalen Collector für Schema-2-Runereignisse ergänzt.
- Mehrere parallele aktive Runs, Quellenlabels und Deduplizierung nach Quelle
  und Run-ID ergänzt; Schema-1-Einträge bleiben als `legacy` lesbar.
- Generischen Testsender `--emit` und lokale `.env`-Konfiguration ergänzt.

### 1.5.0 — 31.10.2026

- Direkten opt-in-Clientmodus `--chat` und `--generate` ergänzt; er ruft
  Ollama ohne Reverse Proxy auf und zeichnet ausschließlich eigene Runs auf.
- Finale Ollama-Metriken werden aus dem `done`-Objekt übernommen, von
  Nanosekunden in Sekunden umgerechnet und als begrenzte, deduplizierte
  `runs.jsonl` gespeichert.
- History zeigt die letzten abgeschlossenen instrumentierten Runs; System-
  Snapshots bleiben getrennt erhalten.

### 1.4.1 — 31.10.2026

- Ollama-Bereich in „Aktueller Run“ und „Geladene Modelle“ geteilt.
- Optionalen JSONL-Run-Eingang über `LLMTOP_RUN_FILE` ergänzt.
- Kontextbalken, Prompt-/Ausgabe-/Gesamttoken und Ausgabe-Rate ergänzt.
- Nicht instrumentierte oder veraltete Runs werden eindeutig angezeigt.

### 1.4.0 — 31.10.2026

- Lokale, begrenzte JSONL-History mit UTC-Zeitstempeln, atomischem Schreiben
  und tolerierter Beschädigung einzelner Zeilen ergänzt.
- Snapshot-Schema für Ollama-, System-, GPU- und Fehlerdaten eingeführt.
- History-Pfad über `LLMTOP_HISTORY_FILE` beziehungsweise `XDG_STATE_HOME`
  konfigurierbar; Standardpfad ist `~/.local/state/llmtop/history.jsonl`.

### 1.3.5 — 31.10.2026

- Hostwerte aus `OLLAMA_HOST` und `--host` werden zuverlässig normalisiert.
- JSON-Antworten und `/api/ps`-Modelllisten werden validiert.
- CSV-Ausgaben von `nvidia-smi` werden robust geparst; Prozentwerte und
  Modell-Offload bleiben innerhalb sinnvoller Grenzen.

### 1.3.4 — 31.10.2026

- Ollama-Speicherfarben bewerten den Offload-Grad der GPU/VRAM-Anzeige: Grün
  oberhalb 55 %, Gelb bei 45–55 % und Rot unterhalb 45 % GPU-Anteil.
- CPU/RAM bleibt gedimmt grau; Rahmen und Label des Speicherbalkens bleiben
  Cyan, fehlende Größen gedimmt als `GPU/CPU n/a`.

### 1.3.3 — 31.10.2026

- Globale Farbrollen für Struktur, Status, GPU-/CPU-Speicher, Sekundärtext
  und Fehler eingeführt.
- Ollama-Speicherbalken an Sensorgeometrie angepasst; GPU und CPU sind mit
  durchgehenden, unterschiedlich gefärbten `#`-Segmenten dargestellt.

### 1.3.2 — 31.10.2026

- Modellname, „Speicher“, Balkenklammern und GPU-Anteil im Ollama-Bereich
  konsequent Cyan dargestellt.
- `r` / `R` startet das Programm nach sauberem curses-Cleanup mit denselben
  Kommandozeilenoptionen neu.

### 1.3.0 — 31.10.2026

- CPU- und GPU-Temperatursensoren ergänzt, inklusive farbiger Textanzeige und
  sysfs-/NVIDIA-Quellen.
- Ollama-Modelle mit hervorgehobenem Namen, gedimmten Metadaten und geteiltem
  GPU-/CPU-Speicherbalken dargestellt.
- Mindesthöhe auf 40×20 angepasst, um zusätzliche Temperaturzeilen zu sichern.

### 1.2.3 — 31.10.2026

- GPU-Power-Balken auf mindestens 115 W Boost-Skala vereinheitlicht; höhere
  gemeldete Grenzen bleiben maßgeblich.
- Leerzeilen zwischen System, GPU, Ollama und History ergänzt; Mindesthöhe auf
  40×18 angepasst.
- CPU-Power nicht ergänzt: Auf dem Zielhost existiert keine zugängliche,
  verlässliche Datenquelle.

### 1.2.2 — 31.10.2026

- GPU-Poweranzeige verwendet bei NVIDIA die effektive Leistungsgrenze als
  Fallback und liest im sysfs-Pfad eine vorhandene Power-Cap.
- Ohne Leistungsgrenze wird die tatsächliche Leistung in Watt als primärer
  Sensorwert statt als gedimmtes Detail hinter `n/a` angezeigt.

### 1.2.1 — 31.10.2026

- Mindesthöhe der Vierbereiche-TUI von 8 auf 14 Zeilen angehoben, damit die
  feste Fußzeile keine Bereichsinhalte überdeckt.

### 1.2.0 — 31.10.2026

- TUI als vierteilige, htop/glances-orientierte Ansicht strukturiert:
  System, GPU, Ollama und History.
- Sensorzeilen für CPU, RAM, GPU, VRAM und Power mit einheitlicher
  Balkenbreite, ausgerichteten Werten und Ampelfarben versehen.
- History als visuellen, gedimmten Platzhalter vorbereitet; keine Speicherung
  oder neue Bedienfunktion.

### 1.1.0 — 31.10.2026

- GPU-Erfassung stabilisiert: Rückgabecode von `nvidia-smi`, sysfs-Fallback,
  mehrere NVIDIA-Geräte und `--no-nvidia` funktionieren konsistent.
- VRAM-Werte auf MiB vereinheitlicht; VRAM- und Power-Anzeige in TUI sowie
  Einzel-Snapshot ergänzt.
- TUI gegen nicht-numerische GPU-Auslastung abgesichert, CPU-Intervallmessung
  korrigiert und Hilfe-Text sichtbar gemacht.
- Fehler von `/api/ps` eindeutig angezeigt.
- README, Status und Code-Docstring bereinigt.

### 1.0.0 — Ausgangsversion

- Ollama-Modellstatus, CPU-, RAM- und GPU-Anzeige in einer curses-TUI.
- Optionen `--host`, `--interval`, `--once`, `--no-nvidia` und `--version`.

## Release-Checkliste

1. `python3 -m py_compile` für alle Quelldateien ausführen.
2. `python3 llmtop.py --version`, `--once` und `--once --no-nvidia` prüfen.
3. `python3 test_llmtop.py` und `python3 open_webui/test_llmtop_run_metrics.py`
   ausführen; beide müssen mit Exit 0 enden.
4. TUI in einem echten Terminal sowie Fehlerfälle mit Mock-Ollama prüfen.
5. `VERSION` in `llmtop.py`, `README.md`, `status.md` und diese Datei abgleichen.
6. Optional `packaging/build_deb.sh` ausführen und das Paket dem Release beilegen.
7. Tag `vX.Y.Z` und GitHub-Release nur nach ausdrücklicher Freigabe erstellen.
