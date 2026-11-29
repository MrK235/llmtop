# Plan: Benchmark für lokale Ollama-Modelle (v2.5.0)

## Ziel

llmtop erhält einen eigenständigen Benchmark-Modus. Er schickt einen festen,
versionierten Aufgabenkatalog unverändert an ausgewählte lokal verfügbare
Ollama-Modelle, erfasst dabei die vorhandenen Run-Metriken (Ladezeit, TTFT,
Prefill, Decode-Rate, Energie) sowie Systemlast und bewertet anschließend
die inhaltliche Qualität der Antworten. Ergebnis ist ein reproduzierbarer
Vergleich „Qualität gegen Geschwindigkeit gegen Energie“ auf der eigenen
Hardware.

## Getroffene Grundsatzentscheidungen

| Thema | Entscheidung |
|---|---|
| Qualitätsbewertung | deterministischer Prüfer je Aufgabe; optional lokales Judge-Modell für offene Aufgaben, Judge-Werte getrennt ausgewiesen |
| Bedienung | eigener curses-Modus `--bench` (Auswahl → Lauf → Ergebnis); ohne TTY oder mit `--once` dieselben Ergebnisse als Text; Haupt-TUI unverändert |
| Datenhaltung | Antworten werden gekürzt in einer eigenen, begrenzten `bench.jsonl` gespeichert; Run-History bleibt inhaltsfrei |
| Struktur | neues Kernmodul `llmtop_bench.py`, Versionssprung auf **2.5.0** |

## Neu gedacht: „ein Prompt für alle Kategorien“

Ein einzelner Prompt kann nicht sinnvoll Code, Rechnen, Faktenwissen und
Formattreue gleichzeitig messen, und eine einzige Stichprobe pro Kategorie
ist statistisch zu schwach. Die Anforderung „ein und derselbe vorgegebene
Prompt“ wird deshalb als **identischer, fester Aufgabenkatalog** umgesetzt:

- Jede Kategorie enthält mehrere fest formulierte Aufgaben.
- Alle Modelle erhalten exakt dieselben Aufgaben, dieselbe Systemanweisung und
  dieselben Optionen.
- Der Katalog trägt eine Version und einen Inhalts-Hash (`suite_id`).
  Ergebnisse sind nur innerhalb gleicher `suite_id` direkt vergleichbar.
- Zwei Profile: `quick` (eine Aufgabe je Kategorie, ca. 2–4 min pro Modell)
  und `full` (alle Aufgaben, optional Wiederholungen).

### Feste Laufparameter (Fairness)

```text
temperature = 0, top_p = 1, seed = 42
num_ctx     = 8192 (für alle Modelle gleich, unabhängig vom Modelldefault)
num_predict = je Aufgabe festgelegte Obergrenze (z. B. 512, Code 1024)
keep_alive  = während des Modellblocks "10m", danach 0 (entladen)
think       = Modelldefault; Thinking-Text zählt für TTFT, nicht für die Bewertung
stream      = true (TTFT-Messung wie im bestehenden Direktclient)
```

GPU-Nichtdeterminismus bleibt möglich; Wiederholungen (`--bench-repeat N`)
liefern Median und Spannweite.

## Kategorien und Prüfer

Alle Prompts sind deutsch, kurz und enthalten das geforderte Antwortformat
explizit. Jede Aufgabe liefert einen Score von 0,0 bis 1,0 (Teilpunkte
erlaubt) plus eine kurze, maschinenlesbare Prüfbegründung.

| Kategorie | Beispielaufgabe | Prüfer |
|---|---|---|
| **Rechnen** | Textaufgabe mit eindeutigem Zahlenergebnis, „Antwort in der letzten Zeile als `ERGEBNIS: <Zahl>`“ | Zahl aus Markerzeile, Toleranz je Aufgabe |
| **Logik** | Reihenfolge-/Zuordnungsrätsel mit genau einer Lösung | normalisierter Vergleich mit Lösungsmenge |
| **Faktenwissen** | stabile, eindeutige Fakten (Einheiten, Geografie, Chemie) | Regex/Alias-Liste, Halluzinationsabzug bei Zusatzbehauptungen in Markerzeile |
| **Code** | Python-Funktion nach Signatur schreiben | Codeblock extrahieren, mit festen Testfällen in isoliertem Python-Prozess ausführen; Score = Anteil bestandener Tests |
| **Strukturierte Ausgabe** | Daten aus Freitext als JSON nach vorgegebenem Schema | `json.loads`, Pflichtfelder, Typen, Werte |
| **Anweisungstreue** | „genau drei Stichpunkte, je max. 12 Wörter, ohne Wort X“ | Formregeln einzeln gezählt (Teilpunkte) |
| **Zusammenfassen** | ca. 400 Wörter Text auf max. 60 Wörter | Pflichtbegriffe (Abdeckung), Längengrenze, Sprache; optional Judge |
| **Langkontext** | ca. 6 000 Token deterministisch erzeugter Text mit eingebetteter „Nadel“ | exakter Wert der Nadel; misst zugleich Prefill bei großem Kontext |
| **Werkzeugaufruf** | `/api/chat` mit `tools`-Definition, Aufgabe erfordert genau einen Aufruf | `message.tool_calls`: Funktionsname, Argumente; Modelle ohne Tool-Support → `n/a` statt 0 |
| **Deutsch/Schreiben** (nur `full`) | kurze formelle E-Mail nach Vorgaben | Sprache, Länge, Pflichtelemente; Judge empfohlen |

Hinweise zu den Prüfern:

- **Antwortbereinigung:** `<think>…</think>` und `message.thinking` werden vor
  der Prüfung entfernt; Markdown-Codezäune werden toleriert.
- **Sprachprüfung** ohne Abhängigkeiten über eine kleine deutsche
  Stoppwortliste (Anteil ≥ Schwelle).
- **Codeausführung:** `sys.executable -I -S` in einem temporären Verzeichnis,
  leere Umgebung, Timeout 5 s, Limits über `resource` (CPU-Zeit, Speicher,
  Dateigröße, keine Kindprozesse). Das ist ein neuer `subprocess`-Aufruf und
  wird in AGENTS.md als Ausnahme festgehalten. `--bench-no-exec` schaltet die
  Ausführung ab; Code-Aufgaben werden dann nur syntaktisch (`ast.parse`) und
  mit `n/a` für Tests bewertet.
- **Judge (optional, `--bench-judge MODELL`):** bewertet nur Aufgaben mit
  `judge: true` nach festem Raster (Korrektheit, Vollständigkeit,
  Formerfüllung, Sprache; je 1–5) mit `format`-JSON und `temperature 0`.
  Judge-Läufe zählen nicht zu den Metriken des bewerteten Modells. Ist der
  Judge zugleich bewertetes Modell, erscheint eine Warnung und der Wert wird
  markiert. Der Judge kann auch nachträglich auf gespeicherte Antworten
  laufen (`--bench-rejudge ID`).

Aggregation:

```text
Kategorie-Score = Mittel der Aufgaben-Scores (n/a ausgeschlossen)
Qualität        = Mittel der Kategorie-Scores (gleich gewichtet), 0–100
Judge           = separater Mittelwert 0–100, nie in "Qualität" eingerechnet
```

Qualität, Geschwindigkeit und Energie werden **nicht** zu einer Gesamtnote
verrechnet. Stattdessen gibt es abgeleitete Kennzahlen: Qualität pro
Sekunde Gesamtlaufzeit und Qualität pro Wh.

## Ablauf eines Benchmarks

1. **Vorprüfung:** `/api/tags` (verfügbare Modelle), `/api/show` je Modell
   (Parameter, Quantisierung, Familie, Kontextlänge, Tool-Fähigkeit),
   `/api/ps` (bereits geladene Modelle). Warnung, wenn fremde Modelle geladen
   sind oder die GPU-Auslastung im Leerlauf über 10 % liegt.
2. **Baseline:** 5 s Leerlauf messen (Leistung, Auslastung, Temperatur) für
   eine optionale idle-bereinigte Energie.
3. **Je Modell** (sequenziell, nie parallel):
   1. andere Modelle über `keep_alive: 0` entladen,
   2. **Kaltstart:** Mini-Request („Antworte nur mit OK“) → Ladezeit,
      Kaltstart-TTFT; geht nicht in die Aufgabenmittel ein,
   3. `/api/ps` → VRAM-Anteil, Offload-Quote (`size_vram / size`),
   4. Aufgaben in fester Reihenfolge × Wiederholungen; jeder Aufruf über eine
      Variante von `run_ollama_request` ohne stdout-Ausgabe, mit Callback für
      Live-Fortschritt und eigenem `EnergyMonitor`,
   5. parallel ein leichter Sampler (500 ms) für CPU, RAM, GPU-Auslastung,
      VRAM-Spitze, Temperatur-Maximum über die bestehenden Quellen,
   6. Modell entladen; optionale Abkühlpause (`--bench-cooldown S`).
4. **Bewertung:** Prüfer laufen nach jeder Aufgabe sofort (Live-Anzeige),
   der Judge erst nach Abschluss aller Modelle (damit kein Modellwechsel die
   Messung stört).
5. **Speichern:** eine Benchmark-Sitzung als ein JSONL-Datensatz.
   Abbruch mit `q`/Strg-C speichert den Teilstand als `status: aborted`.

## Erfasste Metriken je Aufgabe

Aus Ollama (`done`-Objekt, schon im Schema vorhanden):
`prompt_tokens`, `output_tokens`, `load_duration_s`,
`prompt_eval_duration_s`, `eval_duration_s`, `total_duration_s`; abgeleitet
Prefill-Rate und Decode-Tok/s.

Clientseitig: `first_token_duration_s` (TTFT), Wanduhrdauer.

Energie (bestehender `EnergyMonitor`): J je Quelle, J pro 1 000
Ausgabe-Token; keine Addition überlappender Quellen.

System (neu, nur Bench): VRAM-Spitze, RAM-Spitze, mittlere GPU-/CPU-
Auslastung, Temperatur-Maximum, Offload-Quote.

Je Modell aggregiert: Median, Minimum und Maximum über Aufgaben und
Wiederholungen; Kaltstart getrennt.

## Datenmodell `bench.jsonl`

Pfad `$XDG_STATE_HOME/llmtop/bench.jsonl`, atomisches Schreiben über das
vorhandene `write_jsonl`, begrenzt auf 100 Sitzungen bzw. 4 MB (älteste
zuerst entfernt). Antworten werden auf 2 000 Zeichen gekürzt; Prompts werden
nicht gespeichert, nur `task_id` (der Prompt steht im versionierten Katalog).

```json
{
  "schema": "bench-1",
  "bench_id": "uuid",
  "started_at": "UTC", "finished_at": "UTC", "status": "completed",
  "llmtop_version": "2.5.0",
  "suite": {"id": "sha256-…", "version": 1, "profile": "quick"},
  "options": {"temperature": 0, "seed": 42, "num_ctx": 8192, "repeat": 1},
  "host": "http://localhost:11434",
  "hardware": {"cpu": "…", "gpus": ["…"], "ram_gb": 64, "ollama_version": "…"},
  "baseline": {"power_w": {...}, "gpu_util_pct": 2},
  "judge": {"model": "…", "rubric_version": 1},
  "models": [{
    "model": "qwen3.5:4b", "digest": "…", "quant": "Q4_K_M", "params": "4B",
    "cold": {"load_s": 2.1, "ttft_s": 2.6},
    "offload_gpu_pct": 100, "vram_peak_mb": 4100,
    "scores": {"quality": 78, "judge": 72, "categories": {"rechnen": 1.0, "...": 0.5}},
    "summary": {"decode_tps_med": 61.2, "ttft_med_s": 0.21, "prefill_tps_med": 1850,
                "j_per_1k_out": 410, "wall_s": 143},
    "tasks": [{"task_id": "rechnen.1", "rep": 1, "score": 1.0, "check": "ERGEBNIS 42 ok",
               "judge": null, "answer": "…gekürzt…", "metrics": {...}}]
  }]
}
```

Zusätzlich schreibt jeder Aufgabenaufruf wie bisher einen inhaltsfreien
Run mit `source: "bench"` in die Run-History, damit Bench-Läufe auch in der
Haupt-TUI sichtbar sind (Gruppierung nach `bench_id`).

## Bedienung

### Kommandozeile (nur Erweiterungen, nichts umbenannt)

| Option | Funktion |
|---|---|
| `--bench` | Benchmark-Modus; mit TTY curses, sonst Text |
| `--bench-models A,B` | Modelle vorauswählen (ohne TTY Pflicht, `all` erlaubt) |
| `--bench-categories X,Y` | Kategorien einschränken; Standard alle |
| `--bench-profile quick\|full` | Aufgabenumfang; Standard `quick` |
| `--bench-repeat N` | Wiederholungen je Aufgabe (1–10), Standard 1 |
| `--bench-judge MODELL` | optionales Judge-Modell |
| `--bench-no-exec` | Code-Aufgaben nicht ausführen |
| `--bench-cooldown S` | Pause zwischen Modellen |
| `--bench-list` | gespeicherte Sitzungen auflisten |
| `--bench-show ID\|last` | Ergebnisbericht einer Sitzung als Text |
| `--bench-rejudge ID` | Judge nachträglich auf gespeicherte Antworten |

`--bench` kombiniert mit `--once` erzwingt den Textmodus. `--host`,
`--no-nvidia`, `--energy-rapl-sudo`, `--debug` und `--log-file` gelten
unverändert. Exit-Codes: `0` Erfolg, `1` Fehler (z. B. Ollama nicht
erreichbar, kein Modell gewählt), `130` bei Abbruch über Strg-C wie bisher
üblich; keine neuen Codes. `--bench`-Optionen werden in die bestehende
gegenseitig ausschließende Request-Gruppe aufgenommen.

### curses-Bench-Modus: drei Ansichten

Farbschema und Balkengeometrie werden aus `llmtop_tui.py` wiederverwendet
(Cyan Struktur, abgestufte Auslastung, Grün/Gelb/Rot für Status). Score-
Farben: Grün ≥ 80, Gelb 50–79, Rot < 50.

**1. Auswahl**

```text
 llmtop bench · Suite v1 quick (9 Aufgaben)              Ollama ● 0.12.3
 ── Modelle ────────────────────────────────────────────────────────────
 [x] qwen3.5:4b          4B  Q4_K_M  3.4 GB   passt in VRAM
 [x] llama3.2:3b         3B  Q4_K_M  2.0 GB   passt in VRAM
 [ ] gemma3:27b         27B  Q4_K_M 17.0 GB   Offload ~40 % CPU
 ── Kategorien ─────────────────────────────────────────────────────────
 [x] Rechnen [x] Logik [x] Fakten [x] Code [x] JSON [x] Anweisung
 [x] Zusammenfassen [x] Langkontext [x] Werkzeug
 Profil quick · Wdh. 1 · Judge –  · geschätzt ~6 min
 ───────────────────────────────────────────────────────────────────────
 Leertaste wählen · Tab Bereich · p Profil · +/- Wdh. · j Judge · Enter Start · q Ende
```

**2. Lauf**

```text
 llmtop bench · läuft  [######################........]  14/18  00:04:12
 ── Aktuell ────────────────────────────────────────────────────────────
 llama3.2:3b · Code 1/1 · 312 Tok · 74.1 Tok/s · TTFT 0.18s
 ── System ─────────────────────────────────────────────────────────────
 CPU  [####........] 31%   GPU  [##########..] 84%  62°C  71 W
 RAM  [#####.......] 42%   VRAM [####........] 35%
 ── Erledigt ───────────────────────────────────────────────────────────
 qwen3.5:4b   ✓Rechnen ✓Logik ✗Fakten ✓Code ◐JSON ✓Anw ✓Zus ✓Lang ✓Tool  78
 llama3.2:3b  ✓Rechnen ✗Logik ✓Fakten …
 ───────────────────────────────────────────────────────────────────────
 q abbrechen (Teilstand wird gespeichert) · h Hilfe
```

**3. Ergebnis**

```text
 llmtop bench · Ergebnis 29.11.2026 21:14 · Suite v1 quick · Δ zur letzten Sitzung
 Modell         Qual. Judge Tok/s  TTFT Prefill  Load  J/1k  VRAM  Q/Wh
 qwen3.5:4b       78    72   61.2  0.21  1.9k/s  2.1s   410  4.1G   190
 llama3.2:3b      64     –   74.1  0.18  2.4k/s  1.4s   330  2.6G   194
 ── Kategorien (qwen3.5:4b) ────────────────────────────────────────────
 Rechnen ████████ 100  Logik ██████ 75  Fakten ████ 50  Code ████████ 100 …
 ───────────────────────────────────────────────────────────────────────
 ↑↓ Modell · Tab/s sortieren · Enter Details · v Vergleich · q Ende
```

Enter öffnet ein Overlay je Modell mit allen Aufgaben (Score,
Prüfbegründung, Metriken, Antwortvorschau, scrollbar). `v` vergleicht mit
einer früheren Sitzung gleicher `suite_id` (Δ-Spalten).

Bei 40×18 zeigt die Ergebnisansicht nur `Modell · Qual. · Tok/s`, die
Laufansicht nur Fortschritt, aktuelles Modell und eine Sensorzeile.

### Textmodus (`--bench --once`, `--bench-show`)

Fortschritt zeilenweise auf stderr, abschließend dieselbe Ergebnistabelle
und die Kategorie-Scores als Klartext auf stdout. Keine weiteren
Ausgabeformate (JSON-Export ist über `bench.jsonl` bereits gegeben).

## Architektur

```text
llmtop.py ──► llmtop_bench.py ──► llmtop_metrics.py ──► llmtop_sources.py
                    │                  (run_ollama_request, write_jsonl,
                    │                   append_run_history, Formatierer)
                    └──► llmtop_tui.py (nur Farben/Balken-Helfer, read-only)
```

`llmtop_bench.py` gliedert sich in:

- `SUITE`: Aufgabenkatalog als Python-Datenstruktur (kein externes Datenfile),
  `suite_id()` als Hash über Prompts, Prüferparameter und Optionen,
- Prüferfunktionen (rein, ohne I/O außer dem Code-Sandbox-Aufruf),
- `BenchRunner`: Ablauf, Sampler-Thread, Abbruch, Fortschritts-Callbacks,
- Speicherung und Aggregation,
- Text-Renderer und curses-Ansichten (curses-Code für den Bench-Modus liegt
  hier, um `llmtop_tui.py` nicht zu vergrößern; gemeinsame Helfer wie
  `_init_colors`, `_util_color` und Balken werden aus `llmtop_tui.py`
  importiert).

Notwendige kleine Änderung in `llmtop_metrics.py`: `run_ollama_request` erhält
optionale Parameter `echo=False`, `on_chunk=None`, `source="ollama-cli"` und
`extra=None` (z. B. `bench_id`), ohne das bisherige Verhalten von
`--chat`/`--generate` zu ändern; der gesammelte Antworttext wird an den
Aufrufer zurückgegeben, aber nicht in die Run-History geschrieben.

## Umsetzung in fünf Schritten

### 1. Katalog und Prüfer
- `llmtop_bench.py` mit Katalog (`quick`/`full`), Antwortbereinigung und allen
  Prüfern; Code-Sandbox mit Limits und `--bench-no-exec`-Pfad.
- Tests: jeder Prüfer mit richtigen, falschen, teilweise richtigen und
  kaputten Antworten (inkl. `<think>`-Blöcke, Codezäune, ungültiges JSON,
  Endlosschleife im Code).

### 2. Runner, Messung, Speicherung
- `run_ollama_request` erweitern (rückwärtskompatibel).
- Vorprüfung, Baseline, Kaltstart, Modellentladung, Sampler-Thread,
  Abbruch mit Teilstand, `bench.jsonl` mit Begrenzung, Bench-Runs in der
  Run-History.
- Tests mit einem Mock-Ollama (`http.server` im Thread) für Erfolg, Fehler,
  fehlendes `done`, Tool-Calls, Abbruch und Begrenzung der Datei.

### 3. CLI und Textmodus
- Optionen in `llmtop.py`, Textfortschritt, `--bench-list`, `--bench-show`.
- Prüfung: `--bench --once --bench-models …` gegen Mock und gegen ein echtes
  kleines Modell.

### 4. curses-Bench-Modus
- Auswahl-, Lauf- und Ergebnisansicht samt Detail-Overlay, Vergleich,
  kompakter 40×18-Darstellung; Sampler im Hintergrund wie in der Haupt-TUI.

### 5. Judge, Dokumentation, Paket
- `--bench-judge`, `--bench-rejudge`, Raster versioniert.
- `README.md` (Abschnitt „Benchmark“, Optionen, Tasten, Werte), `status.md`
  (Grenzen), `version.md` (2.5.0), `VERSION`, `packaging/build_deb.sh`
  (neue Quelldatei), AGENTS.md (sechstes Kernmodul, `bench.jsonl` mit
  gespeicherten Benchmark-Antworten, `python3`-Sandbox als zulässiger
  `subprocess`-Aufruf).
- Vollständige Validierung nach AGENTS.md §2, danach Commit.

## Bekannte Grenzen (für status.md)

- Ergebnisse gelten nur für die eigene Hardware, Ollama-Version und Suite;
  Vergleich über Sitzungen nur bei gleicher `suite_id`.
- Faktenwissen ist bewusst klein gehalten und kein Ersatz für öffentliche
  Benchmarks; Kontamination der Trainingsdaten ist nicht ausschließbar.
- Deterministische Prüfer bewerten offene Aufgaben nur formal; der Judge ist
  selbst ein Modell und kann irren.
- Thinking-Modelle werden mit ihrem Default betrieben; lange Denkphasen
  verschlechtern TTFT und Laufzeit, nicht aber die Qualitätsbewertung.
- Modelle, die nicht vollständig in den VRAM passen, werden mit Offload
  gemessen und entsprechend gekennzeichnet, nicht ausgeschlossen.
- Die Code-Sandbox begrenzt Ressourcen, ist aber keine vollständige Isolation
  (kein Netzwerk- oder Dateisystem-Namespace).

## Offene Punkte zur Umsetzung

- Gewichtung der Kategorien bleibt zunächst gleich; eine spätere Gewichtung
  wäre eine Suite-Option.
- Konkrete Aufgabeninhalte werden in Schritt 1 ausformuliert und vor dem
  Einfrieren von Suite v1 zur Durchsicht vorgelegt.

## Akzeptanzkriterien

- Alle ausgewählten Modelle erhalten identische Aufgaben und Optionen; die
  `suite_id` ist in jedem Ergebnis gespeichert.
- Jede Aufgabe liefert Score, Prüfbegründung und vollständige Metriken oder
  begründetes `n/a`.
- Fehlende Sensoren, fehlender Tool-Support, Modellfehler und Abbrüche
  führen nie zum Absturz; ein Teilstand bleibt erhalten.
- Bench-Modus funktioniert bei 40×18; Haupt-TUI, `--chat`, `--generate`,
  Collector und bestehende Optionen bleiben unverändert.
- `python3 test_llmtop.py` und alle Prüfungen aus AGENTS.md §2 bestehen.

## Umsetzungsstand (Release 2.5.0)

Alle fünf Schritte sind umgesetzt. Abweichungen vom Plan:

- Exit-Code bei falschen Argumenten ist `2` (argparse), sonst `0`, `1`, `130`.
- `--bench-rejudge` und `--bench-judge` sind in der Request-Gruppe beziehungsweise als Modifikator umgesetzt; in der Auswahl wechselt `j` das Judge-Modell.
- Die Zusammenfassungs-Aufgabe hat rund 270 statt 400 Wörter; der Langkontext-Text rund 14 000 Zeichen.
- Der RAPL-Leser wird für die Sitzung geteilt und nicht je Anfrage neu gestartet.
- Offen: Lauf mit echten Modellen und Energiequellen, Kalibrierung des Langkontext-Textes gegen den Kontext von 8 192 Token.
