# Code- und UI/UX-Review llmtop 2.5.37

Stand: Commit `46f0f66`, 22.12.2026. Reiner Befund, am Code wurde nichts geändert.
Ergänzt am selben Tag um einen Livetest mit echtem Strata- und Ollama-Modell. Neu sind B21 bis B31,
U19 bis U26, E10 und E11. A3, A5 und B17 sind überarbeitet; A5 war zuvor zu eng beschrieben.

## Umsetzungsstand (2.5.44)

Alle Befunde aus A, B und C sind umgesetzt, die Erweiterungen aus E bewusst nicht. Die Abschnitte unten
beschreiben den Stand **vor** der Umsetzung.

| Version | Inhalt | Befunde |
|---|---|---|
| 2.5.38 | Datenverlust und Sicherheit | A4, A5, A6, B10, B11, U2, Verbindungszeitlimits |
| 2.5.39 | Ressourcen | A1, A2, B15 |
| 2.5.40 | Messwerte und Benchmark | A3, B1, B7, B8, B9, B12, B13, B14, B21 bis B26, B28, B30, B31 |
| 2.5.41 | Runs, Adapter, Gateway, Abbruch | B2 bis B6, B16 bis B20, B27, B29, U19, Netztrennung der Code-Aufgaben, begrenzte Merker |
| 2.5.42 | Weboberfläche | U1, U3 bis U9, U20 bis U22, U14 (Web) |
| 2.5.43 | Terminal | U10 bis U18, U23 bis U26 |
| 2.5.44 | Tests unabhängig vom Zustand des Rechners | – |

**Gegengeprüft mit echter Hardware:** RTX 5070 schläft bei offener TUI nach 12 s ein. Strata meldet über
Wiederholungen und Sitzungen hinweg 440 bis 574 Tok/s Prefill (vorher rund 20). Das Gateway braucht 0,09 s
statt 0,82 s je Anfrage. `gemma4:26b-a4b` zeigt 41 % statt 79 % GPU-Anteil.

**Bewusst offen**
- Weboberfläche im Netz ohne Anmeldung (Abschnitt D): Die Lösung ist Erweiterung E8.
- Ursache der schwankenden Strata-Antworten (B21): unbekannt; geändert ist nur die Bewertung der Abstände.
- Modellname `strata` in Pi-Runs (U26): kommt aus der Pi-Konfiguration.
- Lange Funktionen: wie empfohlen nicht eigens umgebaut.
- Nicht mit echten Programmen getestet: Open WebUI, Pi, Hermes. Ihre Adapter sind nur mit Testdoppeln geprüft.

## Ergebnis in Kürze

Der Code ist solide: 163 von 163 Tests laufen durch, die Adapter-Tests ebenso, Modulgrenzen und
Standardbibliothek-Regel werden eingehalten, und beide Oberflächen liefen im Test ohne Absturz.
Fünf Punkte sollten trotzdem zuerst behoben werden:

1. llmtop hält die NVIDIA-Karte dauerhaft wach (rund 4 W, auch wenn nichts läuft).
2. Die offene TUI schreibt etwa 9 GB pro Tag in eine Datei, die niemand liest.
3. Der Prompt-Cache verfälscht Prefill und TTFT im Benchmark, bei Strata und bei Ollama.
4. Ein fehlgeschlagener oder abgebrochener Rejudge löscht die vorhandenen Judge-Werte.
5. Eine `.env` im aktuellen Ordner kann llmtop ein fremdes Programm ausführen lassen und den
   Open-WebUI-Key umleiten.

## Vorgehen und Belegstufen

Gelesen wurden alle Quellmodule, die drei Adapter, die eingebettete Webseite und das Paketskript;
README, `status.md` und Tests nur auszugsweise. Verdachtsfälle wurden mit eigenem Zustandsordner
nachgestellt. TUI (130×40, 80×24, 40×18), Benchmark-Ansicht und Weboberfläche (1440 und 375 Pixel,
hell und dunkel) liefen mit einem Ollama-Ersatz und Kopien der echten History.

- **[N]** nachgestellt oder gemessen
- **[C]** aus dem Code abgeleitet, nicht nachgestellt

**Livetest:** Strata `ukisai-gsq-rco-iq3_s-128k` (RTX 5070) mit Weboberfläche, TUI, kurzen Benchmarks
und Gateway. Danach Strata beendet und Ollama `qwen3.5:9b` über die Weboberfläche geladen, mit
`--chat`, Benchmark und Abbruch. Dabei lief Ollama zunächst **nur auf der CPU**, weil der Docker-Container
seinen GPU-Zugriff verloren hatte (`Failed to initialize NVML: Unknown Error`). Das ist kein Fehler von
llmtop, siehe aber B24 und E10. Nach `docker restart ollama` wurde der Test mit `qwen3.5:9b` und
`gemma4:26b-a4b` auf der GPU wiederholt.

Nicht geprüft: vollständiger Benchmark, echtes Open WebUI, Pi und Hermes,
Strata-Modellwechsel, Installation des Debian-Pakets, andere Rechner, Screenreader.

---

## A. Zuerst beheben

### A1 · NVIDIA-Karte schläft nie ein [N]
`llmtop_sources.py:852` (`nvidia_gpus`), aufgerufen in jedem Sensortakt.

Ohne llmtop ging die RTX 5070 nach etwa 8 Sekunden in den Zustand `suspended`. Mit einer Abfrage pro
Sekunde blieb sie `active` bei 4,1 W. Auf einem Notebook kostet das Akkulaufzeit, und llmtop
verfälscht die Leistung, die es anzeigen soll.

**Vorschlag:** Vor jedem Aufruf `/sys/bus/pci/devices/<id>/power/runtime_status` lesen. Bei
`suspended` kein `nvidia-smi` starten und die Karte als „schläft“ anzeigen. Zusätzlich im Leerlauf
seltener abfragen, sonst verhindert der Takt das Einschlafen. **Aufwand:** klein bis mittel.

### A2 · Unnötige Schreiblast durch `history.jsonl` [N]
`llmtop_tui.py:1490`, `llmtop_metrics.py:1627`.

Alle 5 Sekunden wird die ganze Datei (500 Einträge, 533 594 Byte) neu geschrieben und mit `fsync`
gesichert. Hochgerechnet sind das 9,2 GB pro Tag bei dauerhaft offener TUI. Keine Stelle im Projekt
liest die Datei zur Anzeige. Außerdem fehlt die in `AGENTS.md` verlangte Sperre: Bei zwei
gleichzeitigen Schreibern blieben 60 von 120 Einträgen übrig.

**Vorschlag:** Entweder das Schreiben streichen oder die Daten nutzen (siehe E1). Im zweiten Fall nur
anhängen, einmal pro Minute, selten kürzen und `run_file_lock()` verwenden. **Aufwand:** klein.

### A3 · Der Benchmark misst teilweise den Cache statt des Modells [N]
`llmtop_bench.py` (`_run_one`). Betroffen sind alle Wiederholungen, also auch die Presets `belastbar`
und `streuung`, dazu neue Sitzungen mit einem bereits geladenen Strata-Modell.

| Messung | Prompt-Tokens | Prefill Tok/s | TTFT |
|---|---|---|---|
| Strata, Sitzung `a8011a04`, Wiederholung 1 (Median aus 180) | 276 | 446 | 0,65 s |
| Strata, Wiederholung 2 | 4 | 21 | 0,31 s |
| Strata, Wiederholung 3 | 4 | 20 | 0,26 s |
| Strata live, **neue Sitzung, erste Runde** | 4 | – | 0,09 s |
| Ollama auf CPU, Wiederholung 1 | 225 | 100 | 2,26 s |
| Ollama auf CPU, Wiederholung 2 | 225 | 1600 | 0,15 s |
| Ollama auf GPU, `json.1`, Wiederholung 1 | 320 | 2238 | 0,17 s |
| Ollama auf GPU, `json.1`, Wiederholung 2 | 320 | 7247 | 0,08 s |

Der Fehler geht in beide Richtungen: Strata wirkt beim Prefill zu langsam, Ollama zu schnell. In der
Sitzung `a8011a04` zeigen vier von sechs Modellen 19 bis 22 Tok/s, die anderen 136 und 481. Die Spalte
ist so nicht vergleichbar. Nur die erste Wiederholung zu werten reicht nicht, weil der Cache bei
Strata auch Sitzungen überdauert.

**Vorschlag:** Den Cache umgehen, etwa mit einer zufälligen Kennung am Anfang jedes Prompts. Zusätzlich
gemeldete Cache-Treffer auswerten (Ollama liefert `prompt_eval_cached_count`) und solche Werte aus
Prefill und TTFT ausschließen. Alte Sitzungen mit Wiederholungen kennzeichnen.
**Aufwand:** klein bis mittel.

### A4 · Rejudge kann Bewertungen vernichten [N]
`llmtop_bench.py:2908` und `:3511`.

Mit einem nicht erreichbaren Judge wurde aus dem Wert 90,0 ein leerer Wert, und die Sitzung wurde so
gespeichert. Ein Abbruch mit Strg-C geht durch denselben Zweig.

**Vorschlag:** Neue Werte getrennt sammeln und nur gelungene Bewertungen übernehmen. Ohne einzige
gelungene Bewertung nichts speichern. **Aufwand:** klein.

### A5 · `.env` im aktuellen Ordner ist zu mächtig [N]
`llmtop_metrics.py:132`, `llmtop_strata.py:55`, `llmtop_bench.py:2596`, `llmtop_adapters.py` (`open_webui_config`).

- `LLMTOP_STRATA_BIN=./tool.sh` in einem Testordner wurde von `collect_strata()` ausgeführt. Diese
  Funktion ruft die TUI regelmäßig auf.
- `LLMTOP_CODEX_BIN` wurde durch `--bench-judges` ausgeführt.
- Mit `OPEN_WEBUI_URL` aus der `.env` ging der in `config.json` gespeicherte Open-WebUI-Admin-Key an
  den fremden Server [N]. Die geprüfte Funktion läuft bei `--setup` und **bei jedem Start der TUI** in
  einem Hintergrund-Thread (`llmtop.py:502`) [C]. Die erste Fassung nannte den TUI-Start nicht.

Ausgenutzt wird das nur, wenn llmtop in einem fremden Ordner startet, etwa einem geklonten Repository.

**Vorschlag:** Aus der `.env` nur bekannte Schlüssel übernehmen, Programmpfade nur aus der echten
Umgebung. Den gespeicherten Key nur an die zusammen mit ihm gespeicherte Adresse senden.
**Aufwand:** klein.

### A6 · Eine beschädigte Zeile legt die TUI-Sensoren still [N/C]
`llmtop_metrics.py:382` und `:1627`, `llmtop_tui.py:1458`.

Ungültiges UTF-8 löst in beiden Lesefunktionen `UnicodeDecodeError` aus [N]. Der Sensor-Thread der TUI
hat keinen Schutz, würde also enden, und die Werte blieben ohne Hinweis stehen [C].

**Vorschlag:** Mit `errors="replace"` lesen. Den Durchlauf des Threads absichern und „Werte
veraltet“ anzeigen, wie es die Weboberfläche schon tut. **Aufwand:** klein.

---

## B. Fehler mit begrenzter Wirkung

| Nr. | Befund | Beleg | Vorschlag |
|---|---|---|---|
| B1 | **APU-Erkennung hängt an Position 1** (`llmtop_sources.py:1103`). Bei Intel-iGPU plus AMD-Karte zählten 280 W der Grafikkarte als CPU-Leistung. Mit `--no-nvidia` steht die CPU-Leistung auf `n/a`. | N | APU an Merkmalen erkennen, etwa kleiner fester VRAM (`is_uma_gpu`), nicht am Index |
| B2 | **Kompaktierungen in Open WebUI doppelt gezählt** (`open_webui/llmtop_run_metrics.py:517`): eine ergab 2. | N | `+ delta` entfernen, der Zähler ist dort schon erhöht |
| B3 | **Hängender Collector bremst Open-WebUI-Antworten**: 40 Teilstücke brauchten 4,5 s statt 2 s. Bei beendetem Collector (Verbindung abgelehnt) ist das nicht zu erwarten. | N | Im Hintergrund senden, nach Fehlern kurz pausieren |
| B4 | **Hermes verliert das Abschlussereignis**, wenn der Prozess sofort endet (0 von 10 angekommen; mit 0,1 s Verzögerung 10 von 10). | N | Beim Beenden bis zu 0,5 s auf die Warteschlange warten |
| B5 | **Strg-C bei `--chat`/`--generate`** zeigt einen Traceback, der Run bleibt „aktiv“, bis er abläuft. | N | Unterbrechung abfangen, Run als abgebrochen melden, Exit 130 |
| B6 | **Lange lokale Runs verschwinden nach 90 s** aus „Aktuelle Runs“. CLI und Benchmark melden sich nur bei Start und erstem Token. | N/C | Alle paar Sekunden ein Lebenszeichen schreiben |
| B7 | **Benchmark meldet nach internem Fehler „abgeschlossen“** (`llmtop_bench.py:2429`). | N | Status `failed` setzen |
| B8 | **Webbenchmark kann sich verklemmen** (`llmtop_web.py:578`): Scheitert der Aufbau, heißt es bis zum Neustart „Es läuft bereits ein Benchmark“. | N | `running` erst nach erfolgreichem Aufbau setzen |
| B9 | **Zeitüberschreitung zählt besser als eine falsche Antwort**: gleiches Beispiel 80 statt 40 Punkte. In den vorhandenen Sitzungen kam das nicht vor, dort sind alle 7 Fehler manuelle Abbrüche. Abgebrochene Läufe erscheinen aber mit bis zu 100 Punkten als „bestes Modell“. | N | Zeitlimit mit 0 werten, Teilergebnisse mit „2/30“ kennzeichnen |
| B10 | **Collector und Weboberfläche antworten bei ungewöhnlichen Eingaben nicht**: Nicht-ASCII-Zeichen im Token, JSON-Liste statt Objekt. | N | Token als Bytes vergleichen, Typ prüfen, sonst 400/401/403 |
| B11 | **Der Wert `Infinity` wird gespeichert**, danach scheitert die Daueranzeige mit `OverflowError`. | N | Nur endliche Zahlen annehmen |
| B12 | **`OLLAMA_HOST=0.0.0.0` ohne Port** führt zu Port 80. | N | Port 11434 ergänzen, `0.0.0.0` als `127.0.0.1` ansprechen |
| B13 | **RAPL-Zählerüberlauf ergibt 0 J** (`llmtop_sources.py:1278`). | N | `max_energy_range_uj` berücksichtigen |
| B14 | **VRAM-Hinweis zählt die iGPU mit**: 8,5 GiB statt 8,0 GiB bei der RTX 5070 (`llmtop_bench.py:3637`). | N | Festen iGPU-Speicher auslassen, größte Karte verwenden |
| B15 | **Kontextlimits nachtragen** schreibt die Run-History je Run komplett neu (100 Runs, 100 Schreibvorgänge) und trägt das heutige Limit in alte Runs ein. | N | Gesammelt schreiben oder nur anzeigen |
| B16 | **Strata-Gateway**: Scheitert der zweite Versuch nach 401, fehlt eine saubere Antwort (`llmtop_strata.py:834`). | C | Zweiten Versuch in dieselbe Fehlerbehandlung legen |
| B17 | **Abbruch greift erst beim nächsten Datenpaket.** Live: im Kaltstart nach 3 s, beim Prefill eines langen Textes auf der CPU auch nach mehr als 60 s noch nicht. Das Zeitlimit wird an derselben Stelle geprüft. | N | Verbindung beim Abbruch von außen schließen |
| B18 | **J/1k bei Pi vermutlich zu hoch**: Energie des ganzen Laufs, aber nur Tokens der letzten Antwort. | C | Ausgabetokens aller Schritte zusätzlich summieren |
| B19 | **`--web-open` meldet bei jedem belegten Port „läuft bereits“** (`llmtop_web.py:1370`). | C | Vorher prüfen, ob dort llmtop antwortet |
| B20 | **Download und „Alle aktualisieren“ sind während eines Benchmarks erlaubt** und stören die Messung. | C | Wie Laden und Löschen sperren |
| B21 | **Einzelmessungen schwanken stark, trotz Temperatur 0 und festem Seed.** `logik.1` ergab mit demselben Strata-Modell 27, 100, 0 und 0 Punkte. Im Profil quick verschiebt das die Gesamtnote um bis zu 11 Punkte. Der Hinweis nennt nur 2 Punkte als Rauschen (`SINGLE_RUN_NOISE`). Ollama lieferte auf der GPU bei zwei Aufgaben jedes Mal dieselbe Punktzahl. Ursache bei Strata offen. | N | Rauschgrenze aus Aufgabenzahl ableiten, für Vergleiche 3 Wiederholungen empfehlen |
| B22 | **VRAM-Spitze zählt die iGPU mit**: 7656 statt 7158 MiB. Bei Ollama auf der CPU 501 MiB statt 0. | N | Nur Karten zählen, auf denen das Modell liegt |
| B23 | **Warnung „GPU im Leerlauf ausgelastet“ kommt von der iGPU**: 18 % gemeldet, die RTX 5070 stand bei 0 %. Gemessen wird das Maximum aller Karten. | N | Karte nennen, iGPU ausnehmen |
| B24 | **Benchmark läuft ohne Warnung auf der CPU**, obwohl das Formular „passt in VRAM“ zeigt. Ergebnis: 10 Tok/s, GPU-Anteil 0 %. | N | Bei weniger als erwartetem GPU-Anteil deutlich warnen |
| B25 | **Dauerhaft geladenes Ollama-Modell ist nach dem Benchmark entladen** und wird nicht wiederhergestellt. Strata wird dagegen zurückgestellt. | N | Vorher geladene Modelle merken und neu laden, mindestens darauf hinweisen |
| B26 | **`--once` kennt Strata nicht**: „Kein Modell geladen“ bei 7 GB belegtem VRAM. Uhrzeiten der Run-History stehen in UTC, also eine Stunde falsch (`llmtop.py:164`). | N | `collect_strata()` einbinden, Ortszeit verwenden |
| B27 | **Strata-Gateway kostet rund 0,7 s je Anfrage**: direkt 0,08 s, über das Gateway 0,82 s (Median aus 5). Ursache sind sehr wahrscheinlich mehrere CLI-Aufrufe je Anfrage. | N | Status kurz zwischenspeichern, nur bei Fehlern neu prüfen |
| B28 | **Tokens und Kontext bei Strata zu niedrig**: Bei Cache-Treffern zählt die History 4 statt 415 Prompt-Tokens. Das Kontextlimit fehlt, obwohl es bekannt ist. | N | Volle Prompt-Tokenzahl aus `usage` nutzen, Limit übernehmen |
| B29 | **Beendetes Strata-Modell bleibt etwa 4 s als „ready“ mit 0 GiB stehen.** | N | Ohne Prozess sofort ausblenden |
| B30 | **GPU-Anteil bei Ollama kann grob falsch sein.** `gemma4:26b-a4b`: angezeigt 1,3 GiB VRAM, 0,4 GiB RAM, „79 %“. Tatsächlich belegte der Prozess 7,4 GiB VRAM und rund 17 GiB RAM. Den falschen Wert meldet Ollama 0.40.19 selbst, llmtop übernimmt ihn ungeprüft, auch für die Benchmark-Spalte „GPU %“. | N | Ist die Gesamtgröße kleiner als die Modelldatei, als unplausibel kennzeichnen. Besser den Prozess messen, die Funktion gibt es für Strata schon (`_process_vram`) |
| B31 | **„passt in VRAM“ berücksichtigt den Kontext nicht.** `qwen3.5:9b` lag nach „Laden“ mit 65 536 Token Kontext nur zu 80 % im VRAM, im Benchmark mit 8192 zu 100 %. | N | Kontext einrechnen oder „bei 8k Kontext“ dazuschreiben |

---

## C. UI/UX

### Was gut ist
Einheitliche Farblogik, saubere Leerzustände, Erklärungen an Spaltenköpfen, Hell- und Dunkelmodus,
Tastaturbedienung der Tabellen, Rückgabe des Fokus nach dem Detailfenster. Der Textkontrast liegt
überall bei mindestens 4,5:1, nur Orange im hellen Modus knapp darunter (4,1:1). Beim eigentlichen
Testlauf traten keine Konsolenfehler der Seite auf.

### Weboberfläche

| Nr. | Beobachtung | Vorschlag |
|---|---|---|
| U1 | **Modellfilter zeigt falsche Gruppen** [N]: Filter „gemma4:12b“ zeigt „strata ×8“, obwohl nur 1 Run passt. Kennzahlen oben und Tabelle widersprechen sich. | Gruppenwerte aus den gefilterten Runs bilden |
| U2 | **Judge-Warnung nennt nicht die Ursache** [N]: „5 von 72 bewertet (nicht versucht …)“. Tatsächlich kam dreimal „429 Too Many Requests“. | Ersten echten Fehler nennen (`llmtop_bench.py:2926`), bei 429 warten und erneut versuchen |
| U3 | **„Laden“ hält ein Modell dauerhaft im Speicher** [N], ohne Hinweis. | Serverstandard verwenden oder Dauer am Knopf zeigen |
| U4 | **Modellauswahl im Benchmark**: Zeilen bis 105 Pixel hoch, nur zweieinhalb von sieben Modellen sichtbar, VRAM-Spalte bei 1440 Pixel abgeschnitten. | Hinweis kürzen, Umbruch verhindern |
| U5 | **Runs-Tabelle bei 1440 Pixel 100 Pixel zu breit**, Energie abgeschnitten. | Spalte Prefill früher ausblenden |
| U6 | **Handy, neuer Benchmark**: Seite 451 statt 375 Pixel breit, Formular erst unter der Sitzungsliste. | Kopfzeile umbrechen, Sitzungen einklappen |
| U7 | **Veralteter Hinweis**: „Langkontext ist für num_ctx 8192 ausgelegt“, die Aufgaben nutzen 16 384 und 32 768. | Text aus dem Katalog ableiten |
| U8 | **Kategorie „Schreiben“ ist im Profil quick angehakt**, enthält dort aber 0 Aufgaben. | Ausgrauen |
| U9 | **Barrierefreiheit**: keine Live-Region für Meldungen, `aria-sort` nur in der Modellauswahl, Schließen-Knopf heißt „Esc“, viele Bedienelemente auf dem Handy unter 24 Pixel hoch. | Ergänzen, Knopf mit „Schließen“ beschriften |
| U19 | **Keine Live-Werte bei Benchmark und `--chat`** [N]: Bis zum Ende stehen Tokens und Tok/s auf „n/a“, im Web „Quelle meldet Tokens erst am Ende“. Bei einem Lauf von 22 s bleibt unklar, ob etwas passiert. | Stream-Teile zählen und etwa einmal pro Sekunde melden (löst auch B6) |
| U20 | **„Aktueller Run“ bleibt auf dem beendeten Run stehen** [N], während der nächste schon läuft. | Automatisch zum aktiven Run wechseln, außer bei eigener Auswahl |
| U21 | **Strata-Modell steht unter „Ollama · http://127.0.0.1:11434“**, 26 % VRAM erscheinen rot, obwohl die Aufteilung bei diesem Modell gewollt ist. | Bereich „Geladene Modelle“ nennen, Strata neutral färben |
| U22 | **„Laden“ wird zu früh wieder frei** [N]: Nach 3,6 s klickbar, fertig war das Modell nach 6,6 s. | Ladezustand über das Neuzeichnen hinweg merken |

Zum Kaltstart: Der allererste GPU-Aufruf nach dem Container-Neustart brauchte einmalig 45 s, danach
3,5 s. Die Benchmark-Ansicht zeigte in dieser Zeit nur „Kaltstart“ ohne Hinweis. Eine Meldung wie
„erste Antwort dauert ungewöhnlich lange“ würde helfen.

### Terminal

| Nr. | Beobachtung | Vorschlag |
|---|---|---|
| U10 | **`q` im Detailfenster beendet das Programm** [N]. | Erst das Fenster schließen |
| U11 | **Esc schließt die Hilfe nicht** [N], in der Benchmark-Hilfe schon. | Vereinheitlichen |
| U12 | **80×24 verschenkt Platz**: Ohne Tok/s und Dauer, ältere Runs nur mit Datum ohne Uhrzeit, rechts etwa 15 Spalten leer. Die zweite GPU fehlt. | Uhrzeit und Tok/s aufnehmen |
| U13 | **Fußzeile bei 80×24 ohne `b`** für den Benchmark. | Höher gewichten |
| U14 | **Sprachmix**: „quit, reload, clear, details“ neben deutschen Texten, im Web „unload in“. | Durchgehend Deutsch |
| U15 | **Status nur über Farbe**: Rot heißt auch „nicht installiert“. | Eigenes Zeichen, z. B. `○` für nicht eingerichtet |
| U16 | **Breite Zeichen sprengen den Rahmen** [N], etwa chinesische Zeichen in einer Modellantwort. | Anzeigebreite statt Zeichenzahl verwenden |
| U17 | **History löschen ist endgültig** (mit Rückfrage). | Vorher eine Sicherung anlegen, Anzahl nennen |
| U18 | **`--bench-preset`-Hilfe nennt `schwer` nicht** (`llmtop.py:260`). | Liste aus dem Code erzeugen |
| U23 | **80×24 meldet „Geladene Modelle: 0“**, obwohl ein Strata-Modell läuft [N]. | Strata mitzählen, Modellnamen zeigen |
| U24 | **Strata-Zeile läuft ineinander** [N]: `qwen4-35UkisAI-GSQ-Rctx 131072`. | Spalten trennen und kürzen |
| U25 | **VRAM/RAM-Balken ist bei 0 % und bei 26 % voll gefüllt** [N], die Anteile unterscheiden sich nur in der Farbe. | Eigenes Zeichen für den RAM-Anteil, z. B. `·` |
| U26 | **Ein Modell, vier Namen** (Web und TUI) [N]: `UkisAI-GSQ-RCO-IQ3_S 128K`, `ukisai-gsq-rco-iq3_s-128k`, `qwen4-35b-a3b-ukisai-gsq-rco-iq3_s` und bei Pi nur `strata`. | Überall die Preset-Kennung verwenden |

---

## D. Sicherheit, Wartbarkeit, Tests

- **Weboberfläche im Netz:** `--web-bind 0.0.0.0` erlaubt jedem im Netz Löschen und Benchmarks. Das
  ist dokumentiert, aber riskant. Empfehlung: außerhalb von localhost nur lesen, Steuerung erst mit Passwort.
- **Code-Aufgaben** laufen mit Ressourcengrenzen, aber mit Netz- und Dateizugriff (dokumentiert).
  Wo möglich, das Netz über `os.unshare` abtrennen (erst ab Python 3.12, daher mit Rückfall).
- **Keine Zeitgrenze für Verbindungen** in Weboberfläche und Gateway, der Collector hat 10 s [C].
- **Sehr lange Funktionen:** `_draw` 709 Zeilen, `_run_tui` 438, `main` 305. Beim nächsten Umbau
  abschnittsweise teilen, kein eigenes Projekt daraus machen.
- **Webseite im Python-String:** rund 1750 Zeilen HTML, CSS und JavaScript ohne eigene Prüfung. U1 und
  U7 wären mit wenigen Tests der Seitenlogik aufgefallen.
- **Testlücken:** Für A3, A4, A6, B2, B7, B8 und B10 fehlt offenbar je ein Testfall, denn alle Tests bestehen
  trotz dieser Fehler.
- **Unbegrenzte Merker** in den Adaptern für Hermes und Open WebUI wachsen bei Dauerbetrieb langsam [C].

---

## E. Sinnvolle Erweiterungen

| Nr. | Erweiterung | Nutzen | Aufwand |
|---|---|---|---|
| E1 | **Langzeitverlauf** (Stunde, Tag, Woche) für Temperatur, Leistung und VRAM | Nutzt die Daten aus A2, die heute ungenutzt sind | mittel |
| E2 | **Verbrauch je Tag und Modell**, optional mit Strompreis | Energie wird schon je Run gemessen, es fehlt nur die Auswertung | klein |
| E3 | **Benchmark fortsetzen** nach Abbruch, einzelne Aufgaben wiederholen | Ein Lauf dauerte hier 1 h 53 min | mittel |
| E4 | **Bestenliste über alle Sitzungen** gleicher Suite, mit Qualität gegen Tempo | 45 Sitzungen lassen sich heute nur einzeln ansehen | mittel |
| E5 | **Judge nur für fehlende Antworten** wiederholen | Ergänzt A4 und U2, spart Kontingent | klein |
| E6 | **Filter in TUI und Web** nach Status, Zeitraum und Quelle, dazu CSV-Export der Runs | Bei bis zu 2000 Runs nötig | klein bis mittel |
| E7 | **Warnschwellen** für Temperatur, VRAM und CPU-Auslagerung | Hinweis, wenn ein Modell teilweise auf der CPU läuft | klein |
| E8 | **Nur-Lesen-Modus und Passwort** für die Weboberfläche | Gefahrlose Nutzung vom Handy | mittel |
| E9 | **Prometheus-Endpunkt** `/metrics` | Anbindung an Grafana ohne Abhängigkeit | klein |
| E10 | **Diagnose „Ollama nutzt die GPU nicht“**: Modell zu 0 % im VRAM, Karte aber frei. Bei Docker mit konkretem Hinweis auf den verlorenen GPU-Zugriff | Genau dieser Fall trat im Livetest auf; llmtop zeigte nur „0 % GPU“ | klein |
| E11 | **Gateway-Anfragen als Runs erfassen** | Anfragen über das Strata-Gateway fehlen heute in der History, sofern der Client keinen eigenen Adapter hat | klein bis mittel |

Bewusst nicht empfohlen: Datenbank statt JSONL, Web-Framework, weitere Agent-Adapter ohne konkreten
Bedarf. Das widerspräche dem Leitprinzip und bringt bei dieser Datenmenge wenig.

## Empfohlene Reihenfolge

1. **Datenverlust und Sicherheit:** A4, A5, A6, B10, B11
2. **Ressourcen:** A1, A2, B15
3. **Verlässliche Zahlen:** A3, B21, B22, B23, B24, B28, B30, danach B1, B2, B9, B14, B26, U1, U2
4. **Bedienung:** B17, U3, U10, U19, U20, U23, dann die übrigen Punkte aus C
5. **Erweiterungen:** E10, E2 und E5 zuerst, danach E1 und E4

Jeder Block ergibt einen eigenen Patchstand mit Tests nach `AGENTS.md`.
