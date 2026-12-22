<div align="center">
  <img src="assets/llmtop-logo.svg" alt="llmtop – LLM Terminal Monitor" width="620">
  <p><strong>Terminal-Monitor für Ollama</strong> mit System-, GPU- und Run-Metriken.</p>
</div>

![llmtop-Beispielansicht](assets/llmtop-screenshot.png)

<sub>Beispielansicht aus Version 2.2.4; Kopfzeile, Fußzeile und einige Spalten
sehen in der aktuellen Version anders aus (siehe [TUI-Bedienung](#tui-bedienung)).</sub>

> **Version 2.5.44** · Python-Anwendung aus der Standardbibliothek für Linux.

`llmtop` zeigt den Ollama-Status, lokale CPU-/RAM-/GPU-Sensoren sowie laufende
und abgeschlossene Modell-Runs in einer curses-TUI oder als einmaligen
Text-Snapshot; `--web` stellt dieselben Daten samt Benchmark und Ollama-Verwaltung als lokale
Weboberfläche bereit. Run-Daten bleiben datensparsam: Prompts, Antworten und Tooldaten
werden nicht gespeichert. Einzige Ausnahme sind die gekürzten Antworten auf die
festen Benchmark-Aufgaben in `bench.jsonl` (siehe [Benchmark](#benchmark-für-lokale-modelle)).

## Eigenschaften

- keine pip-Abhängigkeiten; Konfiguration nur über die optionale `.env`, die
  Umgebung oder das Onboarding (private `config.json` unter `$XDG_STATE_HOME/llmtop/`)
- TUI mit Live-Sensoren, Modellstatus, aktuellen Runs und Run-History; Dienste in der Kopfzeile mit Statuszeichen: `●` läuft, `○` nicht eingerichtet, `✗` Fehler (Ollama, Collector, Pi-Adapter installiert, Hermes-Adapter installiert)
- `--once` für Skripte, SSH-Sitzungen und Diagnose ohne curses
- GPU-Erfassung über `nvidia-smi` und sysfs-Fallbacks
- token-geschützter lokaler Collector für Pi, Open WebUI und Hermes Agent
- Hermes/custom-Runs zeigen den bekannten Modellnamen direkt in Quelle und History
- JSONL-Speicherung mit begrenzter Größe und atomarem Schreiben
- optionale Run-Energiequellen: CPU-RAPL, AMD-sysfs und NVIDIA-`nvidia-smi`
- Benchmark für lokale Ollama-Modelle (`--bench`): fester Aufgabenkatalog, Metriken
  und geprüfte Qualität, mit eigener TUI-Ansicht oder als Text

## Voraussetzungen

- Linux
- Python 3.9 oder neuer
- ein erreichbarer Ollama-Server für Modellstatus und Modellliste
- optional: `nvidia-smi` für detaillierte NVIDIA-Werte

Fehlende Hardware, Berechtigungen oder Sensoren führen nicht zum Abbruch;
nicht verfügbare Einzelwerte erscheinen als `n/a`.

## Schnellstart

```bash
python3 llmtop.py                  # Vollbild-TUI
python3 llmtop.py --interval 1    # TUI mit 1 s Aktualisierung
python3 llmtop.py --once          # einmaliger Snapshot
python3 llmtop.py --version
```

Die Ollama-Adresse wird in dieser Reihenfolge bestimmt: `--host`, `OLLAMA_HOST`,
die beim Onboarding gewählte Adresse aus `config.json`, sonst
`http://localhost:11434`. Hostwerte ohne Protokoll werden zu `http://...` ergänzt.

## Installation als Debian-Paket

Zu jedem Release liegt auf GitHub ein `llmtop_<Version>_all.deb`. Es enthält
ausschließlich Projektdateien (Python-Module, die Adapter für Open WebUI, Pi und
Hermes sowie README und Changelog), installiert sie nach `/usr/lib/llmtop` und
legt den Befehl `llmtop` an und trägt zwei Starter mit Symbol ins Anwendungsmenü ein: **llmtop TUI** (öffnet die Terminal-Ansicht im Terminal) und **llmtop Web** (startet `llmtop --web --web-open` im Terminal und öffnet die Oberfläche im Browser; läuft sie schon, wird nur der Browser geöffnet; das Terminal zu schließen beendet den Server). Als Abhängigkeit genügt `python3` (ab 3.9).

```bash
sudo apt install ./llmtop_2.5.44_all.deb
llmtop --version
```

Das Paket selbst baut `packaging/build_deb.sh` (benötigt `dpkg-deb`; Ausgabe
standardmäßig nach `dist/`). Adapter werden weiterhin von llmtop selbst
installiert; Konfiguration und Zustand liegen wie gewohnt unter
`$XDG_STATE_HOME/llmtop/`.

## Kommandozeile

| Option | Funktion |
|---|---|
| `--host URL` | Ollama-Adresse; Standard `$OLLAMA_HOST`, dann Onboarding-Konfiguration, sonst `http://localhost:11434` |
| `--interval SEKUNDEN` | TUI-Aktualisierung; Standard `0.5`, begrenzt auf `0.2`–`60`; `inf`/`nan` werden abgelehnt |
| `--once` | einen Snapshot ausgeben und ohne Vollbild beenden; CPU-Messung 1 s |
| `--no-nvidia` | `nvidia-smi` überspringen und sysfs verwenden |
| `--chat JSON` | direkten Streaming-Request an `/api/chat` instrumentieren; die Ollama-Antwort erscheint unverändert als NDJSON auf stdout |
| `--generate JSON` | direkten Streaming-Request an `/api/generate` instrumentieren |
| `--energy-rapl-sudo` | bei `--chat`, `--generate` oder `--bench` CPU-RAPL über vorhandenes sudo-Caching lesen |
| `--bench` | Benchmark für lokale Ollama-Modelle ausführen (siehe [Benchmark](#benchmark-für-lokale-modelle)) |
| `--bench-models A,B` | Modelle für `--bench` (kommagetrennt oder `all`); im Textmodus Pflicht, in der TUI Vorauswahl |
| `--bench-categories X,Y` | Kategorien einschränken; Standard alle |
| `--bench-profile quick\|full\|hard` | Aufgabenumfang (9 / 19 / 30 schwere Aufgaben mit Teilpunkten); Standard `quick` |
| `--bench-repeat N` | Wiederholungen je Aufgabe (1–10); Standard 1 |
| `--bench-judge QUELLE` | optionaler Judge für offene Aufgaben: Ollama-Modell oder lokal installiertes Agent-CLI (`codex`, `codex:MODELL`, extern; siehe [Judge](#judge-optional)); nur mit `--bench` oder `--bench-rejudge` |
| `--bench-backend {ollama,strata}` | Backend für `--bench`: `ollama` (Standard) oder `strata` (OpenAI-kompatibler Server, `/v1/chat/completions`); gilt für Textmodus und Bench-TUI (Judges dann nur Agent-CLIs, Ollama-Judges nur mit Ollama-Backend in der Weboberfläche). In der Weboberfläche zeigt „Neuer Lauf“ die Modelle beider Quellen zusammen (Auswahl „alle Quellen / nur Ollama / nur Strata“ ist nur ein Filter); Ollama- und Strata-Modelle lassen sich in einem Lauf vergleichen. Adresse und Key werden automatisch vom laufenden Strata übernommen (siehe [Strata-Anbindung](#strata-anbindung)); ein gesetzter Key in `LLMTOP_STRATA_KEY` (oder `STRATA_API_KEY`) in Umgebung oder `.env` hat Vorrang, nie als Argument |
| `--strata-gateway` | Gateway für Open WebUI starten (siehe [Strata-Anbindung](#strata-anbindung)); mit `--gateway-bind ADRESSE` und `--gateway-port PORT` (Standard 11437) |
| `--strata-url URL` | Strata-Adresse; Standard `LLMTOP_STRATA_URL` oder `http://127.0.0.1:8080`; nur mit `--bench-backend strata` |
| `--bench-judges` | verfügbare Judge-Quellen mit Status anzeigen (Ollama-Modelle, Agent-CLIs) |
| `--bench-no-exec` | Code-Aufgaben nicht ausführen, nur Syntax prüfen |
| `--bench-cooldown S` | Pause in Sekunden zwischen Modellen (0–3600) |
| `--bench-think an\|aus\|auto` | Denkmodus der Modelle: `aus` unterdrückt den Denkblock, `an` erzwingt ihn, `auto` (Standard) lässt den Modellstandard |
| `--bench-preset NAME` | Vorbelegung für Profil, Aufgaben, Wiederholungen, Pause und Modellparameter (siehe [Presets](#presets)); ausdrücklich gesetzte `--bench-*`-Optionen haben Vorrang |
| `--bench-num-predict N` | Ausgabelimit in Tokens für alle Aufgaben (1–131072); Standard je Aufgabe. Ohne Angabe erhalten Denkmodelle automatisch 4096 Tokens Reserve für den Denkblock |
| `--bench-list` | gespeicherte Benchmark-Sitzungen auflisten |
| `--bench-show ID` | Bericht einer Sitzung ausgeben (`last` oder ID-Präfix) |
| `--bench-export ID` | Sitzung als Datei exportieren; `--bench-format csv\|json` (Standard json: vollständige Sitzung inkl. gekürzter Antworten sowie je Aufgabe Prompt, Stufe, Ausgabelimit und Werkzeuge; csv: eine Zeile je Modell), `--bench-detail` (csv je Aufgabe mit Prompt und allen Aufgabenmetriken), `--bench-answers` (zusätzlich Antwort-Spalte), `--bench-out DATEI` (Standard stdout). In der Bench-TUI schreibt `e` alle Varianten ins Arbeitsverzeichnis, die Weboberfläche bietet Download-Knöpfe |
| `--bench-rejudge ID` | gespeicherte Antworten nachträglich mit `--bench-judge` bewerten |
| `--web` | lokale Weboberfläche mit Monitor, Runs, Benchmark und Ollama-Verwaltung starten (siehe [Weboberfläche](#weboberfläche)) |
| `--web-bind ADRESSE` | Bind-Adresse der Weboberfläche; Standard `127.0.0.1` |
| `--web-open` | nur mit `--web`: die Oberfläche nach dem Start im Standardbrowser öffnen (Python-`webbrowser`); läuft auf dem Port bereits ein Server, wird nur der Browser geöffnet und mit Exit 0 beendet |
| `--web-port PORT` | Port der Weboberfläche; Standard `11436` (`0` wählt einen freien Port) |
| `--web-allow-host NAME` | zusätzlich erlaubter Host-Name der Weboberfläche (z. B. ein DNS-Name im LAN); mehrfach möglich |
| `--collector` | lokalen Collector als blockierenden Dienst starten |
| `--collector-bind ADRESSE` | Collector-Bind-Adresse; Standard `127.0.0.1` |
| `--collector-port PORT` | Collector-Port; Standard `11435` |
| `--emit DATEI` | Schema-2-Ereignis aus Datei oder `-` an den Collector senden |
| `--install-open-webui-adapter` | Open-WebUI-Filter per Admin-API installieren und aktivieren |
| `--install-hermes-adapter` | natives Hermes-Plugin validieren und installieren |
| `--setup` | interaktives Onboarding für erkannte Dienste starten |
| `--discover` | lokale, Docker- und LAN-Dienste anzeigen |
| `--reset-setup` | gespeicherte Onboarding-Konfiguration nach Bestätigung löschen; ohne Terminal oder Bestätigung bleibt sie erhalten (Exit `1`) |
| `--debug` | technische Diagnosemeldungen aktivieren |
| `--log-file DATEI` | Diagnosemeldungen in eine private Logdatei schreiben |
| `--version` | Versionsnummer ausgeben und beenden |

Beispiele:

```bash
python3 llmtop.py --host http://127.0.0.1:11434 --once
python3 llmtop.py --once --no-nvidia
python3 llmtop.py --chat @request.json
python3 llmtop.py --generate '{"model":"qwen3.5:4b","prompt":"Hallo"}'
python3 llmtop.py --emit event.json
```

`--energy-rapl-sudo` ist ausschließlich mit `--chat`, `--generate`, `--bench` oder `--web`
erlaubt; `--web-bind`, `--web-port`, `--web-allow-host` und `--web-open` gelten nur zusammen mit `--web`; die `--bench-*`-Optionen gelten nur zusammen mit `--bench`. Ohne TTY
beendet sich der normale Vollbildmodus mit Exit-Code `1`; verwende dann `--once`.
`--chat` und `--generate` lesen das JSON direkt aus dem Argument, mit `@DATEI`
aus einer Datei oder mit `-` von stdin.

| Exit-Code | Bedeutung |
|---|---|
| `0` | Erfolg |
| `1` | kein Terminal für TUI oder `--setup`, `--reset-setup` ohne Bestätigung, Benchmark-Fehler |
| `2` | ungültige Argumente sowie Fehler bei Collector, `--emit`, `--chat`/`--generate`, Adapter-Installation, Onboarding oder Logging |
| `130` | Benchmark oder `--chat`/`--generate` mit Strg-C abgebrochen; der Stand ist gespeichert |

## TUI-Bedienung

| Taste | Wirkung |
|---|---|
| `q` / `Q` | offenes Fenster (Details, Hilfe) schließen, sonst beenden |
| `Esc` | Details oder Hilfe schließen |
| `r` / `R` | Programm mit denselben Optionen neu starten |
| `o` / `O` | Onboarding nach Bestätigung neu starten und die Konfiguration neu laden |
| `x` / `X` | sichtbare sudo-Abfrage für CPU-RAPL öffnen |
| `h` / `H` | Hilfe und Sensorquellen ein-/ausblenden |
| `b` / `B` | Benchmark-Ansicht öffnen; `q` führt von dort zurück in die TUI |
| `-` | Aktualisierungsintervall halbieren, mindestens `0.2 s` |
| `+` / `=` | Aktualisierungsintervall verdoppeln, höchstens `60 s` |
| `a` / `A` | Fokus zwischen aktuellen Runs und History wechseln; der fokussierte Bereich ist im Abschnittstitel hervorgehoben |
| `Tab` / `Shift-Tab` | History-Sortierspalte wechseln |
| `s` / `S` | Sortierrichtung wechseln |
| `Enter` | Metadaten des History-Eintrags als Overlay anzeigen; `Enter`, `Esc`, `q` oder `Leertaste` schließen es, `Pos1`/`Ende` springen an Anfang und Ende |
| `Leertaste` | History-Gruppe auf- oder zuklappen |
| `←` / `→` | Gruppe zu- oder aufklappen |
| `↑` / `↓` | Cursor bewegen |
| `Bild↑` / `Bild↓` | seitenweise bewegen |
| `Pos1` / `Ende` | ersten oder letzten History-Eintrag wählen |
| `c` / `C` | Run-History nach Bestätigung leeren; der vorige Stand bleibt als `runs.jsonl.bak` |
| Maus | Rad scrollt History, aktuelle Runs oder Detailfenster; Klick wählt eine History-Zeile, erneuter Klick klappt eine Gruppe auf bzw. öffnet die Details, Doppelklick öffnet sie direkt. Text markieren im Terminal weiterhin mit gedrückter Umschalttaste |

Die Mindestgröße beträgt `40×18`. Kleine Terminals (unter 26 Zeilen) verwenden
eine kompakte Ansicht mit der wichtigsten GPU (eigene Grafikkarte vor iGPU) samt
VRAM, ab 24 Zeilen auch der zweiten, und den Namen der geladenen Modelle (Ollama und Strata). In der vollen Ansicht verteilt die TUI die Höhe nach Inhalt: leere Bereiche
belegen eine Zeile, geladene Modelle bleiben immer sichtbar (bei wenig Platz als
Kurzzeile) und die History erhält den Rest. Tabellenspalten werden nach Priorität
verteilt: Quelle und Kontextbalken werden zuerst gekürzt, das Modell erst danach,
Zahlen nie (dann entfällt lieber eine Spalte, der Kontextbalken vor Dauer und Tok/s);
Kürzungen zeigen `…`. Zeiten erscheinen in Ortszeit mit Datum, unter 80 Spalten heute
als `HH:MM`, sonst als `TT.MM`. Die Fußzeile zeigt je nach Breite die wichtigsten Tasten, `q` und `h`
immer. Hilfe (`h`) und Detail-Overlay (Enter) sind überall verfügbar; das Overlay
zeigt je Lauf zuerst beschriftete Kernwerte und darunter die Rohdaten.

Die TUI zeichnet nur bei neuen Messwerten, Tastendruck oder einmal je Sekunde
neu, liest die Run-History nur bei geänderter Datei neu ein und verwendet den
Hintergrund des Terminals (auch helle oder transparente Themes). `Esc` reagiert
ohne Verzögerung.

## Angezeigte Werte

### System

- CPU-Auslastung aus `/proc/stat`
- CPU-Modell, nutzbare logische Kerne und CPU-Temperatur
- CPU-Power mit Fallback-Kette:
  1. Leistung der AMD-APU (Grafik im Prozessor, erkannt am Sensor `vddnb`), unabhängig von ihrer Position in der GPU-Liste
  2. eindeutig zugeordnetes CPU-hwmon
  3. TUXEDO Control Center über lesendes D-Bus
  4. optionaler privilegierter RAPL-Helper
  5. direkter RAPL-Zähler als letzte Instanz
- RAM-Auslastung und verfügbarer Speicher aus `/proc/meminfo`, unter
  Berücksichtigung geeigneter cgroup-Grenzen

Wenn die APU-Leistung als CPU-Power verwendet wird, wird sie
nicht zusätzlich als GPU-Power dargestellt. Andere GPUs zeigen ihre eigenen
verfügbaren Powerwerte weiterhin an.

### GPU und Modelle

- mehrere DRM-GPUs bleiben sichtbar und werden über PCI-Bus-ID bzw. sysfs
  zusammengeführt
- Schläft eine NVIDIA-Karte (Stromsparmodus, sysfs `power/runtime_status`), zeigt llmtop „schläft“
  und ruft `nvidia-smi` nicht auf, weil das die Karte wecken würde. Ist sie untätig, pausiert die
  Abfrage nach drei Messungen bis zu 20 s, damit sie einschlafen kann; sobald sie wieder arbeitet,
  wird normal gemessen. Der Benchmark misst immer.
- Meldet Ollama eine Speichergröße, die deutlich kleiner als die Modelldatei ist, misst llmtop den
  VRAM am Modellprozess (`nvidia-smi --query-compute-apps`, „am Prozess gemessen“); ist das nicht
  möglich, steht `n/a`.
- NVIDIA bevorzugt `nvidia-smi`; AMD nutzt amdgpu-sysfs; Intel verwendet
  bekannte i915-/xe- und generische GT-Busy-Dateien; fehlen sie (typisch bei
  Intel-iGPUs), wird die Auslastung aus der RC6-Ruhezeit (`rc6_residency_ms`)
  genähert, die erste Messung bleibt `n/a`
- GPU-Auslastung, Temperatur, VRAM und verfügbare Powerwerte
- APU-Power wird nicht doppelt als GPU-Leistung angezeigt, wenn sie
  bereits die CPU-Power liefert
- geladene Ollama-Modelle aus `/api/ps` mit Name, Größe, VRAM-Anteil,
  Quantisierung, Kontextlimit, Runner und Ablaufzeit
- laufende Strata-Modelle (Erkennung über `strata launch --status`) in derselben Karte
  wie Ollama-Modelle, mit Preset-Name, Familie, Quantisierung, Kontext (Engine-
  Kommandozeile, sonst Preset), KV-Format sowie RAM und VRAM des Strata-Prozessbaums
  (`/proc`, VRAM per `nvidia-smi --query-compute-apps`, sonst DRM-fdinfo; ohne
  Messung `VRAM n/a`); in TUI und Weboberfläche, auch wenn Ollama nicht läuft
- in Pi verwendete Cloud-Modelle (z. B. Claude über `anthropic`, ChatGPT über
  `openai`/`openai-codex`) als einzeilige Karte unter den Ollama-Modellen mit
  Familie, Provider, Kontextlimit und Zustand `Pi · aktiv` beziehungsweise
  `Pi · bereit`; `--once` zeigt sie als `Pi-Cloud-Modell …`, die Kompaktansicht
  als `Geladene Modelle: N + K Pi-Cloud`

Die Modellkarte zeigt die Aufteilung von VRAM und CPU/RAM (`… MiB VRAM · … MiB RAM`).
Die Ablaufzeit erscheint als `m:ss`, ab einer Stunde als `h:mm h`, ab einem Tag in
Tagen und bei `keep_alive -1` als „dauerhaft geladen“. GPU-Auslastungs- und
Temperaturfarben dienen der Orientierung; nicht verfügbare Einzelwerte bleiben
`n/a`.

### Runs und Kontext

Instrumentierte Runs zeigen, soweit vom Provider geliefert:

- Quelle und Provider
- Modell, Status und Identität
- Prompt-, Ausgabe- und Gesamttoken
- Kontextverbrauch und Kontextlimit
- Ausgabe-Rate und Dauer
- Prefill-Dauer/-Rate und Zeit bis zum ersten Token, sofern echte Provider- oder Adapterwerte vorliegen
- Anzahl erfolgreicher Kontext-Compactions für Pi, Open WebUI und Hermes Agent
- bei Hermes zusätzlich Plattform, Laufart, Aktivität, API-/Toolzähler und Elternlauf
- Hermes-Tokens als Agenten-Summe und Kontext als letzter bestätigter Providerkontext
- Dauer kompakt in Minuten und Stunden, sofern verfügbar
- bei Open WebUI und lokalen Pi-Ollama-Runs zusätzlich Verbrauch in Wh, sofern gemessen; laufende
instrumentierte Runs aktualisieren den Wert bereits während des Laufs

Aktuelle Runs und History verwenden dieselben Tabellenwerte. In ausreichend
breiten Tabellen stehen Prefill und TTFT als getrennte Spalten mit reinen
Zeitwerten (`s`, `m`, `h`); in schmaleren Ansichten bleiben sie im Overlay,
`--once` oder als `n/a` verfügbar. In Aktuelle Runs werden die Run-Zeilen cyan dargestellt; Gruppenüberschriften sind grau und
unterstrichen. Kontext und Tok/s behalten ihre dynamischen Statusfarben. Die
aktuellen Runs bleiben unabhängig von der History-Sortierung nach unveränderlicher
Startzeit angeordnet. In der Tokenspalte werden Kontextverbrauch und Limit als
`16.7/32.8k` zusammengefasst; der Kontextbalken zeigt daneben nur den Prozentwert.
Die History kann nach Zeit, Quelle, Modell, Status, Tokens, Kontextverbrauch, Tok/s
und Dauer sortiert werden; zusätzlich kann nach `Komp.` sortiert werden. Pi-Runs werden nach `session_id`, Open-WebUI-Runs bevorzugt
nach `chat_id` gruppiert. Eingeklappte Gruppen repräsentieren den neuesten
abgeschlossenen Run; die Gruppenzeile summiert Komp.-Zähler und Dauer aller enthaltenen
Runs; Tok/s stammt vom repräsentativen Run. Bei mehreren Läufen zeigt das Overlay zusätzlich ein gefülltes Token-Stufendiagramm über die Session; Kompaktierungen werden im
Diagramm markiert. Run-Nummern stehen zentriert unter dem Diagramm; bei langen
Sessions fasst das Diagramm die Runs in nummerierte Zeitabschnitte zusammen.
Einzelne Runs belegen im Diagramm höchstens vier Zeichen; bei einem breiten Terminal
nutzt das Overlay die verfügbare Breite für weitere Runs. Aufgeklappt erscheinen die Einzelruns.

Der Pi-Adapter aktualisiert den Session-Kontext während des laufenden Agenten-
Laufs und unmittelbar vor dem Abschluss erneut. Open-WebUI-Runs übernehmen einen
bereits im Request vorhandenen Session-Kontext vor dem ersten Provider-Chunk.
Der letzte Kontextwert derselben Chat-/Session-ID wird beim nächsten Run sofort
angezeigt und anschließend durch neue Werte ersetzt. Der Collector kann diesen
Wert auch nach einem Adapter-Neustart aus der Run-History übernehmen. Die Dauer
aktiver Runs läuft lokal sekündlich weiter; WebUI-Lebenszeichen aktualisieren
sie ebenfalls jede Sekunde. Pro WebUI-Chat wird nur der neueste aktive Run
angezeigt, sodass ein frisches Ergebnis nicht parallel als Doppelzeile stehen
bleibt. Fehlt ein vorheriger Kontextwert, steht zu Beginn `n/a`. Es werden nur
explizite Usage-/Kontextzähler verwendet, keine Textschätzungen. Einzige Ausnahme sind
laufende `--chat`-, `--generate`- und Benchmark-Anfragen: Ollama und Strata melden Token
erst am Ende, daher zeigt llmtop bis dahin eine Schätzung aus dem Stream mit `~`. Dadurch übernimmt die History
den letzten verfügbaren Live-Stand. Fehlen Providerwerte, zeigt llmtop `n/a`
statt einer Schätzung. Die TTFT wird beim ersten inhaltlichen Stream-Delta
gemessen; die Prefill-Dauer wird nur aus echten Providerwerten übernommen.
Die Tabellenspalten `PREF` und `TTFT` enthalten ausschließlich Dauerwerte,
keine kombinierten P-/T-Kürzel.

## Benchmark für lokale Modelle

`llmtop --bench` schickt einen festen, versionierten Aufgabenkatalog unverändert an
ausgewählte, lokal installierte Ollama-Modelle, erfasst dabei die Run-Metriken und
prüft anschließend die Qualität der Antworten. Ergebnis ist ein reproduzierbarer
Vergleich von Qualität, Geschwindigkeit und Energie auf der eigenen Hardware.

```bash
python3 llmtop.py --bench                                   # TUI: Auswahl, Lauf, Ergebnis
python3 llmtop.py --bench --bench-models qwen3.5:4b,llama3.2:3b --once   # Textmodus
python3 llmtop.py --bench --bench-models all --bench-profile full --bench-repeat 3
python3 llmtop.py --bench --bench-models a:1b --bench-judge b:7b
python3 llmtop.py --bench --bench-models a:1b --bench-judge codex   # CLI als Judge (extern)
python3 llmtop.py --bench-judges                                    # Judge-Quellen anzeigen
python3 llmtop.py --bench --bench-backend strata --bench-models all  # laufendes Strata-Modell (Key in .env)
python3 llmtop.py --bench-list
python3 llmtop.py --bench-show last
python3 llmtop.py --bench-export last --bench-format csv --bench-out ergebnis.csv
```

Mit einem Terminal öffnet `--bench` die eigene Ansicht; aus der laufenden TUI
öffnet die Taste `b` dieselbe Ansicht, `q` führt dann zurück (Collector und
Adapter laufen währenddessen weiter). Mit `--once` oder ohne Terminal läuft der
Textmodus (Fortschritt auf stderr, Bericht auf stdout).
Exit-Codes: `0` Erfolg, `1` Fehler (unbekanntes Modell, fehlendes
`--bench-models`, Ollama nicht erreichbar, kein Modell bewertet), `130` Abbruch
mit gespeichertem Teilstand; falsche Argumente beendet argparse mit `2`.

### Presets

Ein Preset belegt typische Einstellungen vor. Es ist kein eigener Modus: Suite-ID,
Speicherung und Vergleichbarkeit ergeben sich wie bei manuell gewählten Werten.
Ausdrücklich gesetzte Optionen (`--bench-think`, `--bench-repeat` …) überschreiben
das Preset; in der Weboberfläche lädt „Preset laden …“ (Bereich *Ablauf*) die Werte
in die Felder, die danach frei änderbar sind.

| Preset | Einstellungen | Zweck |
|---|---|---|
| `standard` | Katalogwerte, `quick`, 1 Wiederholung | Vergleich mit Sitzungen gleicher Suite-ID |
| `ohne-denken` | `think aus` | Antwortqualität ohne Denkaufwand; gpt-oss (nicht abschaltbar) läuft mit `low` |
| `mit-denken` | `think an` | Qualität von Denkmodellen mit Nachdenken; Ausgabelimit und Zeitlimit wachsen automatisch mit |
| `belastbar` | `full`, 3 Wiederholungen, 30 s Pause | verlässliche Tok/s- und Energiewerte (dauert lange) |
| `streuung` | `temperature 0.7`, kein fester Seed, 3 Wiederholungen | zeigt die Streuung `±` und ob Abstände zwischen Modellen belastbar sind |
| `schwer` | Profil `hard`, 1 Wiederholung | alle 30 Aufgaben bis zu den schwersten; trennt starke Modelle |
| `schnelltest` | nur Rechnen, JSON, Werkzeug | Funktionsprüfung in unter einer Minute je Modell |

Beispiel: `llmtop --bench --bench-models qwen3.5:4b --bench-preset mit-denken`.
Bei Temperatur 0 mit festem Seed sind die Antworten mit Ollama in der Regel reproduzierbar;
Wiederholungen mitteln dann nur Tok/s und Energie. Strata antwortet auch dann nicht immer gleich. Für Qualitätsstreuung braucht es
`streuung` (Temperatur > 0 ohne Seed).

### Aufgaben und Fairness

Alle Modelle erhalten dieselben Aufgaben und Einstellungen: Temperatur 0, `top_p` 1,
Seed 42, Kontext 8192, je Aufgabe festes Ausgabelimit, `keep_alive` 10 m. Die
Suite hat eine Version und eine Prüfsumme (`suite_id`); Ergebnisse sind nur bei
gleicher `suite_id` direkt vergleichbar. Modelle laufen nacheinander und werden
vor jedem Modell und danach entladen. Vor jedem Modell wird der Kaltstart mit einer
Mini-Anfrage getrennt gemessen und fließt nicht in die Aufgabenmittel ein.

| Kategorie | Prüfung |
|---|---|
| Rechnen | mehrere beschriftete Zahlen (`A1:` …) mit Toleranz, je Zahl ein Punktanteil |
| Logik | Zuordnung beziehungsweise Reihenfolge, Teilpunkte je Position |
| Fakten | Antwortliste mit Alias-Abgleich |
| Code | Python-Funktion wird extrahiert und mit festen Tests in einem begrenzten Prozess ausgeführt |
| JSON | gültiges JSON, Schlüssel, Typen und Werte |
| Anweisung | Formregeln (Anzahl, Wortgrenzen, verbotene Wörter oder Zeichen) einzeln gezählt |
| Zusammenfassen | Pflichtbegriffe, Längengrenze, Sprache; optional Judge |
| Langkontext | Werte in langem Text (Nadeln, Korrekturen, Zählen), je Antwort ein Punktanteil |
| Werkzeug | `tool_calls` mit Funktionsname und Argumenten; Modelle ohne Werkzeug-Fähigkeit erhalten `n/a` |
| Schreiben (ab `full`) | formelle E-Mail: Anrede, Gruß, Länge, Sprache, Pflichtinhalte; optional Judge |

`quick` führt eine Aufgabe je Kategorie aus (ohne Schreiben), `full` zwei, `hard`
alle (siehe „Schwierigkeit und Stufen“). Jede
Aufgabe liefert 0,0 bis 1,0 mit kurzer Prüfbegründung; nicht prüfbare Aufgaben
zählen als `n/a` und gehen nicht in Mittelwerte ein. `Qual.` ist das gleich
gewichtete Mittel der Kategorien (0–100). Qualität, Tempo und Energie werden
bewusst nicht zu einer Gesamtnote verrechnet; abgeleitet werden nur Qualität je
Wh (`Q/Wh`) und je Sekunde.

### Schwierigkeit und Stufen

Alle Aufgaben stammen aus einem gemeinsamen, bewusst schweren Katalog (30
Aufgaben, Suite v2). Jede Aufgabe enthält mehrere Teilergebnisse oder Regeln und
liefert Teilpunkte statt nur richtig/falsch; die Profile wählen nur die Stufe:

| Profil | Aufgaben | Inhalt |
|---|---|---|
| `quick` | 9 | eine schwere Aufgabe je Kategorie (ohne Schreiben) |
| `full` | 19 | zusätzlich die zweite Aufgabe je Kategorie und eine Schreibaufgabe |
| `hard` | 30 | alle Aufgaben bis zu den schwersten (Langkontext bis 32k, Zählen, Nachfragen) |

Die Stufen sind aufsteigend schwerer. Alte Sitzungen (Suite v1) sind mit v2 nicht
vergleichbar (andere `suite_id`). Starke Modelle erreichen trotzdem nicht mehr
durchgehend 100; die Ergebnisansicht weist bei ≥ 99 Punkten mehrerer Modelle mit
„Decke erreicht“ darauf hin.

| Kategorie | Aufgaben |
|---|---|
| Rechnen | Zug mit Teilstrecken und Halt-Falle, Salzlösung mit zweimaligem Austausch, Arbeitsleistung mit Wechsel der Arbeiter, Annuitätendarlehen über 24 Monate; je drei Zwischenergebnisse |
| Logik | Fünf-Personen-Rätsel mit Haus, Getränk und Haustier (11 Hinweise), Ehrliche und Lügner (6 Personen), Sechs-Personen-Rätsel (18 Hinweise); alle eindeutig lösbar (im Test per Brute Force geprüft) |
| Fakten | seltenere Fakten, dazu je zwei bzw. eine nicht beantwortbare Frage, auf die `unbekannt` erwartet wird (sechs Antworten je Aufgabe) |
| Code | `parse_duration`, Ausdrucksauswertung `evaluate` mit Priorität, Rechtsassoziativität und unärem Minus, `order_tasks` (kleinste topologische Reihenfolge, Zyklen); 9–21 Tests je Aufgabe inklusive erwarteter `ValueError` |
| JSON | Rechnung mit Rabatt, Mehrwertsteuer und Brutto (berechnet), relative Datumsangaben und Nettopreis, Tagung mit Teilnehmenden, `null` und berechneten Kosten; jedes Feld zählt einzeln |
| Anweisung | Fünf-Zeilen-Gedicht mit Akrostichon, genauer Wortzahl und Wortzählung; Länderliste absteigend sortiert mit Längen-, Anfangsbuchstaben- und Ausschlussregel; vier Sätze mit acht Satz- und Wortregeln |
| Zusammenfassen | Protokoll in drei Stichpunkten (höchstens 40 Wörter, sechs Pflichtinhalte) und Störungsbericht in zwei Sätzen (sechs Pflichtinhalte); Judge optional |
| Langkontext | etwa 10k bis 20k Token: aktualisierter Wert, mehrstufiger Verweis (Leitung wechselt, Büro und Standort), Zählen eines Wortes mit ähnlichem Ablenker und Korrektur eines Codes (Kontext 16k bzw. 32k) |
| Werkzeug | drei Aufrufe mit Einheiten- und Fahrenheit-Umrechnung, Kette mit vorliegendem Werkzeugergebnis, Nachfrage statt Raten bei fehlenden Pflichtangaben, Währungsumrechnung plus Kalendertermin mit relativem Datum |
| Schreiben | Bewerbungsabsage und Produkttext mit Absatz-, Wort-, Stil- und Inhaltsregeln (Judge optional) |

Langkontext-Aufgaben setzen `num_ctx` auf 16384 bzw. 32768 (ein größerer
eingestellter Wert bleibt) und haben ein zwei- bzw. dreifaches Zeitlimit. `quick`
dauert dadurch länger als früher; Denkmodelle mit `think an` brauchen
entsprechend mehr Zeit.

### Prompt-Cache, Zeitlimit und Teilergebnisse

- **Prompt-Cache:** Server beantworten wiederholte Prompts aus dem Cache. Prefill und TTFT eines Modells
  sind deshalb nur der Median der Messungen ohne nennenswerten Cache-Anteil (`timing_tasks`); meldet der
  Server den Anteil nicht, zählt nur die erste Wiederholung. Strata behält Prompts auch zwischen Sitzungen:
  Dort beginnt die Systemanweisung jeder Anfrage mit einer zufälligen Kennung (`[Lauf …]`), die Suite-ID
  bleibt gleich. Ältere Sitzungen werden beim Lesen entsprechend korrigiert.
- **Zeitlimit:** Eine Aufgabe ohne Antwort im Zeitlimit zählt 0 Punkte. Abbrüche und Serverfehler bleiben `n/a`.
- **Teilergebnisse:** Modelle mit unvollständigen Aufgaben (etwa nach einem Abbruch) werden gekennzeichnet
  („2/30 Aufgaben“) und gelten nicht als bestes Modell, solange es vollständige Ergebnisse gibt.
- **Geladene Modelle:** Vor dem Lauf geladene Ollama-Modelle lädt der Benchmark danach mit gleichem Kontext wieder.
- **GPU:** VRAM-Spitze, Last und Temperatur zählen nur Karten, auf denen Modelle liegen können, nicht die iGPU
  neben einer eigenen Grafikkarte. Läuft ein passendes Modell ganz oder teilweise auf der CPU, steht eine Warnung
  in der Sitzung. „passt in VRAM“ gilt für 8k Kontext.

### Streuung und Aussagekraft

Mit `--bench-repeat N` (N ≥ 2) und Temperatur > 0 (Preset `streuung`) zeigt die
Ergebnisansicht die Spalte `±`: die Standardabweichung der Qualität über die
Wiederholungen. Bei Temperatur 0 mit festem Seed liefern Wiederholungen dasselbe
Ergebnis (`±` 0). `Voll%` ist der Anteil der Aufgaben mit voller Punktzahl. Unter
der Tabelle erscheint ein Hinweis, wenn der Abstand zweier benachbarter Modelle
nicht größer als die Streuung ist („Nicht unterscheidbar“); ohne Wiederholungen
gelten Abstände bis zum Gewicht einer Aufgabe als nicht belastbar („Einzelmessung“, `quick` rund 11,
`full` rund 5, `hard` rund 3 Punkte). `±` und `Voll%`
stehen auch in der Weboberfläche, im Export (`quality_sd`, `quality_reps`,
`tasks_perfect`) und in der Sitzung.

### Gemessene Werte

Je Aufgabe: Prompt-/Ausgabetoken, Ladezeit, TTFT, Prefill- und Decode-Rate, Energie
(J je 1 000 Ausgabetoken, je Quelle ohne Addition überlappender Messbereiche),
VRAM-Spitze, RAM-Spitze, mittlere CPU-/GPU-Auslastung, GPU- und CPU-Leistung sowie
maximale GPU- und CPU-Temperatur. Je Modell: Medianwerte (Leistung) und Höchstwerte
(Temperatur), angezeigt als Spalten `Watt` und `°C` (GPU, ersatzweise CPU; in der
Weboberfläche zeigt der Tooltip beide), Kaltstart, Kaltstart, Anteil im VRAM (`/api/ps`),
Quantisierung und Größe. Fehlende Sensoren oder Rechte bleiben `n/a`.

### Judge (optional)

`--bench-judge QUELLE` lässt einen Judge die offenen Aufgaben (Zusammenfassen,
Schreiben) nach festem Raster bewerten: Korrektheit, Vollständigkeit, Format,
Sprache, je 1–5, mit strukturierter JSON-Antwort bei Temperatur 0. Der Judge
läuft erst nach allen Modellen. Seine Werte erscheinen getrennt in der Spalte
`Judge` (0–100) und fließen nie in `Qual.` ein. Bewertet der Judge sich selbst,
steht eine Warnung in der Sitzung. `--bench-rejudge ID --bench-judge QUELLE`
bewertet gespeicherte Antworten nachträglich neu; Hinweise früherer Judge-Läufe
werden dabei ersetzt.

**Judge-Quellen.** `QUELLE` ist ein installiertes Ollama-Modell (lokal, wie bisher) oder
ein auf dem Rechner vorhandenes Agent-CLI mit eigener Anmeldung. Unterstützt ist
`codex` (Codex CLI, `codex:MODELL` wählt ein Modell; ohne Angabe gilt der Standard des
CLI). Ein installiertes Ollama-Modell gleichen Namens hat Vorrang; `ollama:NAME` erzwingt
das Ollama-Modell. `--bench-judges` zeigt alle Quellen mit Status (`bereit`,
`nicht gefunden`, `nicht angemeldet`, `defekt`), Version und Fundort; die TUI zeigt sie
in der Zeile „Judge-Quellen“ der Auswahl (Taste `j` wechselt durch Ollama-Modelle und
bereite CLIs), die Weboberfläche im Formular „Neuer Lauf“ (gruppierte Auswahl, Feld für
das CLI-Modell, Liste der Quellen mit Status).

- *Auffinden:* nichts ist an ein System gebunden. Reihenfolge: `LLMTOP_CODEX_BIN`
  (Pfad oder Name; gesetzt zählt nur dieser Eintrag, auch in `~/.config/llmtop/.env`), `codex` im `PATH`,
  dann übliche Orte (`~/.local/bin`, `~/.npm-global/bin`, `~/.bun/bin`, `~/.volta/bin`,
  `~/.cargo/bin`, `~/.nvm/versions/node/*/bin`, `/usr/local/bin`, `/usr/lib/*/resources`,
  `/opt/*/resources`, `~/.codex/plugins/.plugin-appserver`). Geprüft werden `--version`,
  `exec --help` (welche Optionen das CLI kennt; nicht Unterstütztes entfällt) und
  `login status`. Das Ergebnis gilt 60 Sekunden; `r` in der TUI und das Neuladen der
  Weboberfläche prüfen neu.
- *Aufruf:* `codex exec` je Antwort, Prompt über stdin, in einem leeren temporären
  Ordner, mit `-s read-only`, `--ephemeral`, `--ignore-user-config`, `--ignore-rules`
  und strengem `--output-schema` (nur wenn das CLI sie kennt). Die Codex-Konfiguration
  (`config.toml`) wird bewusst nicht gelesen, die Anmeldung schon. Der Prompt untersagt
  Werkzeuge; `LLMTOP_*`-Variablen (etwa das Collector-Token) bleiben dem Prozess
  verborgen. Zeitlimit 180 s je Bewertung; Abbruch beendet die ganze Prozessgruppe.
- *Extern:* Aufgabe und Antwort (je höchstens 2 000 Zeichen) gehen an den Dienst hinter
  dem CLI (Codex: OpenAI). Das ist nur mit ausdrücklicher Wahl der Fall; Textmodus,
  TUI und Weboberfläche weisen darauf hin, die Sitzung vermerkt `external`, die
  CLI-Version und den Tokenverbrauch (`judge.usage`, etwa 11 000 Eingabe-Tokens je
  Bewertung durch den Agent-Rahmen von Codex; die Abrechnung zählt gegen den Tarif
  des CLI). Die Temperatur lässt sich bei CLIs nicht festlegen, Judge-Werte
  schwanken daher stärker als bei einem lokalen Modell mit Temperatur 0.

Der Aufruf eines Ollama-Judges schaltet das Denken aus (`think: false`) und erlaubt bis zu 1024
Ausgabe-Tokens, damit auch Denkmodelle eine gültige Bewertung liefern. Fällt eine
Bewertung aus, steht der Grund je Aufgabe in der Sitzung (`judge_error`, etwa
„leere Antwort (Ausgabelimit erreicht, Denkmodell?)“ oder „keine gültige Bewertung
im Raster“). Der Bericht nennt die Zählung („Judge: … · 3 von 5 bewertet“), die
Spalte `Judge` zeigt `n/a` bei Ausfall, ein Hinweis fasst die Ursache zusammen,
und die Weboberfläche markiert fehlgeschlagene Aufgaben mit „Fehler“. Nach drei
Fehlern in Folge wird der Judge abgebrochen; die übrigen Antworten gelten dann
als „nicht versucht“.

### Ansicht

| Ansicht | Tasten |
|---|---|
| Auswahl | `↑`/`↓` Cursor, Leertaste wählen, `Tab` Modelle/Kategorien, `a` alle Modelle, `p` Profil, `+`/`-` Wiederholungen, `e` Code ausführen, `j` Judge, `r` Modelle neu suchen, `l` Liste gespeicherter Sitzungen (neueste vorausgewählt, `Enter` öffnet), `h` Hilfe, `Enter` Start, `q` Ende. Reine Embedding-Modelle sind markiert und nicht wählbar |
| Lauf | `q` fragt nach, `q` oder `j` bestätigt den Abbruch (jede andere Taste setzt fort); der Teilstand wird als `abgebrochen` gespeichert. Anzeige: Fortschritt, Restzeit, aktuelle Aufgabe, CPU (Last, Leistung, Temperatur), RAM, jede GPU mit VRAM, Häkchen-Raster (✓ voll, ◐ teilweise, ✗ falsch, – n/a) |
| Ergebnis | `↑`/`↓` Cursor, `Pos1`/`Ende` erstes/letztes Modell, `Tab`/`Shift-Tab` Sortierspalte, `s` Richtung, `Enter` Detail-Overlay mit allen Aufgaben (`Esc`/Leertaste schließt), `v` Vergleich mit der letzten Sitzung gleicher Suite (Δ Qualität, Δ Tok/s), `l` Sitzungsliste, `h` Hilfe, `n` neuer Lauf, `q` Ende. Zeiten in Ortszeit; Watt und °C älterer Sitzungen werden aus den Aufgabenwerten abgeleitet |

Die Ansicht funktioniert ab `40×18`; schmale Terminals blenden Spalten aus.

### Speicherung und Datenschutz

Sitzungen liegen in `$XDG_STATE_HOME/llmtop/bench.jsonl` (Pfad überschreibbar mit
`LLMTOP_BENCH_FILE`), begrenzt auf 100 Sitzungen beziehungsweise 4 MB, atomar und
mit privaten Rechten geschrieben. Gespeichert werden Scores, Prüfbegründungen,
Metriken und die auf 2 000 Zeichen gekürzten Antworten auf die festen
Benchmark-Aufgaben; Prompts stehen nur im Katalog. Jede Aufgabe erscheint
zusätzlich als inhaltsfreier Run mit Quelle `Bench` in der Run-History, gruppiert
nach Sitzung.

Code-Aufgaben laufen in einem eigenen Python-Prozess (`-I -S`, leere Umgebung,
temporäres Verzeichnis, Limits für CPU-Zeit, Speicher und Dateigröße, Zeitlimit).
Die Ergebniskennung erhält der Prüfprozess über stdin, und die gemeldete Zahl
bestandener Tests wird auf die Testanzahl begrenzt. Das ist keine vollständige
Isolation; `--bench-no-exec` prüft Code nur auf Syntax.

## Strata-Anbindung

Strata ist ein lokaler OpenAI-kompatibler Inferenzserver (ein Modell je laufendem Start, Key-geschützt).
llmtop braucht dafür keine Pflege von Adresse oder Key:

1. Ausdrücklich gesetzte Werte gewinnen: `--strata-url`, `LLMTOP_STRATA_URL`, `LLMTOP_STRATA_KEY` (Umgebung, `./.env`, `~/.config/llmtop/.env`). Nennt nur die `./.env` eine nicht lokale Adresse, gilt für sie auch nur der Key aus dieser Datei.
2. Fehlt etwas, fragt llmtop das offizielle `strata`-CLI (`strata launch --status --output json`, `strata launch --show-key --preset NAME`; 5 s Zeitlimit, 20 s im Speicher zwischengespeichert). So folgen Adresse und Key jedem Neustart. Wird ein gesetzter Key abgelehnt (etwa nach einem Neustart mit neuem Key), holt llmtop den aktuellen automatisch.
3. Läuft nichts oder fehlt das CLI, zeigt die Oberfläche einen Hinweis („Strata lädt noch das Modell“, „Kein Strata-Key …“, „nicht erreichbar“).

Der Key wird nie gespeichert oder geloggt. Strata hält nur dann einen festen Key, wenn der Start über ein gespeichertes Preset
(`strata launch --preset NAME`) oder mit `--api-key`/`--api-key-env` erfolgt; ein Start ohne Preset erzeugt jedes Mal einen neuen Key.

**Alle Strata-Modelle im Benchmark.** Strata bedient je Start ein Modell; die gespeicherten Presets
(`strata launch --list-presets`) sind die Modelle. Mit strata-CLI bietet das Strata-Backend (`--bench-backend strata`, Weboberfläche,
Bench-TUI) alle Presets zur Auswahl an (`--bench-models all` nimmt alle). Der Lauf startet jedes gewählte Preset nacheinander
(`strata launch --preset NAME --restart --yes --no-tui`, danach Warten auf „ready“; ein Wechsel dauert je nach Modell Minuten) und sendet an
den Modellnamen, den der Server nennt. Nach dem Lauf stellt llmtop den vorher laufenden Start wieder her (Sitzungswarnung „Strata wieder auf …“;
war er ohne Preset gestartet, lässt er sich nicht zurückstellen). Ein Preset, das erst heruntergeladen werden müsste, wird nie still nachgeladen:
sein Eintrag scheitert mit Hinweis. Ohne CLI oder bei Adresse eines anderen Rechners gilt der Server wie er ist (ein Modell, kein Wechsel).

**Gateway für Open WebUI** (`llmtop --strata-gateway [--gateway-bind ADRESSE] [--gateway-port PORT]`, Standard `127.0.0.1:11437` plus das Docker-Gateway
von Open WebUI): ein OpenAI-kompatibler Proxy (`/v1/models`, `/v1/chat/completions`, `/v1/completions`) mit **festem Key**
(`LLMTOP_GATEWAY_KEY` oder 0600-Datei `$XDG_STATE_HOME/llmtop/strata-gateway.key`, wird beim ersten Start angelegt und ausgegeben).
Er listet alle Presets als Modelle, startet bei einer Anfrage an ein nicht laufendes Preset das passende (laufende Anfragen werden vorher beendet,
Streams erhalten währenddessen Kommentarzeilen als Lebenszeichen) und reicht die Anfrage mit dem jeweils aktuellen Strata-Key weiter. Strata selbst braucht
keinen festen Key mehr. In Open WebUI: Verbindungen → OpenAI-API → URL `http://host.docker.internal:11437/v1`, Key aus der Gateway-Ausgabe.
Ohne Key kein Zugriff; das Gateway startet nichts außer gespeicherten Presets und lädt nie Modelle herunter.

## Weboberfläche

```bash
python3 llmtop.py --web                       # http://localhost:11436/
python3 llmtop.py --web --web-port 8080 --no-nvidia
```

`--web` startet einen lokalen HTTP-Server aus der Standardbibliothek
(`llmtop_web.py`) und blockiert bis `Strg+C`. Die Seite ist vollständig
eingebettet und lädt keine externen Ressourcen; sie funktioniert offline und
folgt dem Farbschema der TUI (Cyan für Struktur, abgestufte Auslastungsfarben,
Grün/Gelb/Rot für Temperatur und Status) in einem hellen und dunklen Modus.

| Bereich | Inhalt |
|---|---|
| Monitor (`1`) | nur aktuelle Daten, keine vergangenen Runs: Panel **Status** mit den aktuellen Werten als Balken (CPU, CPU-Power, Temperatur, RAM, jede GPU mit Last, VRAM, Temperatur und Power); Panel **Aktueller Run** mit Kennzahlen (Laufzeit, TTFT, Prompt, Ausgabe, Tok/s, Kontext, Energie) und Liniendiagrammen über die Laufzeit des Runs (Ausgabe-Tokens, Tok/s, GPU-Last, Leistung GPU+CPU), bei mehreren aktiven Runs umschaltbar; geladene Ollama-Modelle mit VRAM-/RAM-Aufteilung und Entladezeit; Panel **Verlauf** über die volle Breite mit Liniendiagrammen der letzten zwei Minuten (CPU-Last, RAM, GPU-Last, VRAM, CPU-/GPU-Power, CPU-/GPU-Temperatur; nur vorhandene Quellen, feste Skalen) |
| Runs (`2`) | sortier- und filterbare Run-History (bis 2000 Runs) mit Kennzahlen zu Tokens, Kontext, Tok/s, Prefill, TTFT, Dauer und Energie, gruppiert wie in der TUI; Klick auf einen Run öffnet alle Details; die Spaltenköpfe erklären beim Überfahren den jeweiligen Messwert (ebenso in Benchmark-Rangliste, Modellauswahl und Ollama-Verwaltung) |
| Benchmark (`3`, `b`) | Ergebnisliste links (mit „+ Neuer Lauf“ und laufendem Benchmark; Sitzungen nach Tagen gruppiert, je Sitzung Uhrzeit, Profil, Suite-ID, Status, die besten drei Modelle mit Qualitätsbalken, Qualität und Tok/s, Aufgaben, Modellzahl, Dauer, Judge, Hinweise und angepasste Parameter), Hauptbereich mit drei Ansichten: **Neuer Lauf** (nach Spaltenkopf sortierbare Modelltabelle, Standard: Name aufsteigend mit Parametergröße, Quantisierung, Größe, maximalem Kontext, Fähigkeiten und VRAM-Hinweis; Aufgaben und Ablauf mit gruppierter Judge-Auswahl (Ollama lokal, Agent-CLI extern), Feld für das CLI-Modell, Hinweis zur Datenweitergabe und Liste der Judge-Quellen mit Status; Modellparameter eingeklappt unter **Erweiterte Einstellungen**, die Kopfzeile nennt geänderte Werte auch im geschlossenen Zustand; Laufzeitschätzung), **Laufender Benchmark** (Fortschritt mit Kategorie, Wiederholung, Ø Score und Ø t/s des aktuellen Modells, Warteschlange aller gewählten Modelle mit Status, Ø Score, Ø t/s, Ø TTFT, Gesamtdauer und Stromverbrauch je Modell samt Summenzeile, Aufgabenprotokoll, Sensoren, Abbrechen) und **Ergebnis** (Judge-Quelle mit „extern“, CLI-Version, Bewertungen und Tokenverbrauch, sortierbare Rangliste, Vergleich zur vorherigen Sitzung gleicher Suite, verwendete Modellparameter, Kategorie-Matrix, Aufgabendetails samt gespeicherter Antwort; „Einstellungen übernehmen“ lädt Modelle, Aufgaben und Parameter in einen neuen Lauf) |
| Ollama (`4`) | Verwaltung des Ollama-Servers: Kennzahlen (Modelle, belegter und freier Speicher, geladene Modelle), sortier- und filterbare Modelltabelle mit Fähigkeiten, Familie, Parametergröße, Quantisierung, Größe, maximalem Kontext und Ladezustand; **Herunterladen** per Name (`/api/pull`, mit Fortschritt, Rate, Restzeit und Abbrechen) sowie **Alle aktualisieren** (lädt jedes installierte Modell nacheinander neu; Ollama überträgt nur Geändertes, der Download-Eintrag zeigt „aktualisiert“ oder „bereits aktuell“, lokal erstellte Varianten ohne Registry-Eintrag melden einen Fehler), **Laden** mit wählbarem `keep_alive` und **Entladen**, **Löschen** (mit Rückfrage); Klick auf ein Modell zeigt Details aus `/api/show` (Metadaten, Parameter, System-Prompt, Template, Modelfile, Lizenz), **Kopieren** unter neuem Namen und **Variante erstellen** (`/api/create` mit eigenen Parametern wie `num_ctx`, `temperature`, `num_gpu` und optionalem System-Prompt). Panel **Konfiguration**: Umgebungsvariablen des Servers (`OLLAMA_KEEP_ALIVE`, `OLLAMA_CONTEXT_LENGTH`, `OLLAMA_NUM_PARALLEL`, `OLLAMA_FLASH_ATTENTION`, `OLLAMA_KV_CACHE_TYPE` u. a.) samt Standardwert und Erklärung; geänderte Werte ergeben ein Snippet für Docker Compose, `docker run` oder `systemctl edit` |

Die Seite nutzt die Fensterbreite bis 2400 px (Rand wächst mit). Der Monitor
zeigt Status links und aktuellen Run, Ollama und Verlauf rechts; im Benchmark
stehen Ergebnis und Kategorien ab 2100 px nebeneinander, die Konfiguration der
Ollama-Verwaltung wächst mit. Unter 1400 px entfallen in Runs und Rangliste
weniger wichtige Zahlenspalten (Prompt und Prefill ab 1600 Pixel abwärts, Laden ab 1400; Werte bleiben in den
Details), lange Quellen werden mit Tooltip gekürzt, Fähigkeiten und Hinweise
brechen um. Geprüft ohne waagerechtes Scrollen bei 1280, 1440, 1920 und 2560 px.

Sensoren werden jede Sekunde, Ollama alle zwei Sekunden in eigenen Threads
gelesen. Die Seite fragt den Status jede Sekunde ab; ist der Server nicht
erreichbar, wird die Anzeige abgeblendet („Werte von …“) und der Abstand bis
auf 30 s verlängert. Die Run-History wird nur im Bereich Runs alle fünf
Sekunden geladen, unveränderte Daten antworten mit `304` (ETag). Die Ansichten
werden per DOM-Abgleich aktualisiert, sodass Fokus und Klicks erhalten bleiben.
Bedienung per Tastatur: `1`–`4` und Pfeiltasten wechseln die Bereiche, Tab
erreicht Tabellenzeilen, Sitzungen und Sortierköpfe, Enter/Leertaste öffnet sie.
Feste iGPU-Speicherbereiche (sysfs, ≤ 2 GiB) erscheinen neutral (Cyan) und
zählen im VRAM-Verlauf nur ohne eigene Grafikkarte. Wie die TUI startet `--web` bei Bedarf den lokalen Collector, damit
Adapter-Runs live erscheinen. Ein Benchmark läuft über denselben Runner wie
`--bench` und wird in `bench.jsonl` gespeichert; je Server läuft höchstens ein
Benchmark gleichzeitig. Esc oder „Schließen“ schließt das Detailfenster. „Aktueller Run“ folgt dem
laufenden Run; ein angeklickter Run bleibt ausgewählt, solange er angezeigt wird.

Die Graphen zum aktuellen Run verwenden nur gemeldete und gemessene Werte:
Laufzeit, GPU-Last und Leistung werden während des Runs jede Sekunde erfasst,
die Energie daraus aufsummiert (mit `~` gekennzeichnet, bis der Run einen
eigenen Messwert liefert). Ausgabe-Tokens und Tok/s erscheinen als Verlauf, wenn
die Quelle sie live meldet (Adapter von Open WebUI, Pi und Hermes); direkte
Runs (`--chat`, `--generate`, Benchmark) melden Tokens erst am Ende.

Modellparameter im Benchmark (Weboberfläche): `temperature` (0–2), `top_p`
(0–1), `top_k` (1–1000), `min_p` (0–1), `repeat_penalty` (0,5–2), `seed`,
`num_ctx` (256–1048576), `num_predict` (überschreibt das Ausgabelimit aller
Aufgaben; leer = Wert je Aufgabe), `keep_alive` (z. B. `10m`, `1h`, `0`,
`-1`) und `think` (`auto` = Modellstandard, `an`, `aus`; wird als `think` an
Ollama übergeben). Denkmodelle verbrauchen ihr Ausgabelimit sonst beim
Nachdenken. Deshalb passt der Benchmark `think` je Modell an: Modelle ohne
Denkfähigkeit (`/api/show`) erhalten das Feld nicht, Denkmodelle bekommen ohne
ausdrückliches `num_predict` 4096 Tokens Reserve und das doppelte Zeitlimit; bei
HTTP 400 wird einmal ohne `think` wiederholt. Beides gibt es auch auf der Kommandozeile (`--bench-think`,
`--bench-num-predict`). Standard sind die festen Werte des Katalogs (`temperature 0`, `top_p 1`,
`seed 42`, `num_ctx 8192`, `keep_alive 10m`); ein geleertes Feld überlässt den
Wert dem Modell. Alle Modelle eines Laufs erhalten dieselben Parameter.
Abweichende Werte ergeben eine eigene Suite-ID, sodass nur Sitzungen mit
gleichen Einstellungen verglichen werden; die Standardwerte behalten die
bisherige Suite-ID. Die Sitzung speichert die verwendeten Parameter; die
Sitzungsliste markiert angepasste Läufe mit „Param.“.

Ollama-Verwaltung: Alle Aktionen laufen über die Ollama-API des mit `--host`
gewählten Servers. „Laden“ in der Liste nutzt die Verweildauer des Servers (`OLLAMA_KEEP_ALIVE`),
im Detailfenster lässt sie sich wählen. Laden, Entladen, Löschen, Downloads und neue Varianten sind gesperrt, solange ein
Benchmark aus der Weboberfläche läuft. Ein abgebrochener Download lässt die
bereits geladenen Teile bei Ollama liegen; ein erneuter Download setzt dort fort.
Die Serverkonfiguration bietet Ollama nicht per API an. llmtop liest sie nur bei
lokalem Ollama, in dieser Reihenfolge: laufender Docker-Container mit
„ollama“ im Image (`docker inspect`, inklusive Compose-Datei und Modell-Volume),
Umgebung eines lesbaren `ollama serve`-Prozesses (`/proc/<pid>/environ`),
`Environment=`/`EnvironmentFile=` aus `ollama.service` samt Drop-ins. llmtop
schreibt keine Konfiguration; geänderte Werte erscheinen als kopierbares
Snippet, das nach einem Neustart des Dienstes wirkt.

Die Run-History im Bereich Runs gruppiert mit
derselben Logik wie die TUI: Open WebUI nach Chat-ID, Pi nach Session, Hermes
nach Lineage beziehungsweise Session, Benchmark-Runs nach Sitzung; Runs ohne
solche Kennung bleiben einzeln. Die Gruppenzeile (`▸`, `Modell ×N`) zeigt die
Werte des neuesten Runs, Dauer und Energie als Summe; ein Klick klappt die
Einzelruns auf, „alle aufklappen“ öffnet alle Gruppen. „Details“ zeigt
Gruppensummen und die Tokens je Run als Balkendiagramm (Prompt/Ausgabe).

Schutz: Standardmäßig lauscht der Server nur auf `127.0.0.1`. Anfragen mit
fremdem `Host`-Header werden abgewiesen (Schutz vor DNS-Rebinding); das Starten
und Abbrechen eines Benchmarks sowie alle Aktionen der Ollama-Verwaltung verlangen das zufällige Sitzungstoken der
ausgelieferten Seite. Mit `--web-bind 0.0.0.0` ist die Oberfläche bewusst im
Netzwerk erreichbar, ohne Anmeldung – nur in vertrauenswürdigen Netzen
verwenden. Auch dann prüft der Server den `Host`-Header: erlaubt sind
IP-Adressen, `localhost`, der eigene Rechnername (auch mit `.local`) und mit
`--web-allow-host` freigegebene Namen. Fremde DNS-Namen werden abgewiesen,
damit eine Webseite im Browser per DNS-Rebinding weder Seite noch Token lesen
kann. Wer die Oberfläche über einen eigenen DNS-Namen öffnet, gibt ihn mit
`--web-allow-host` frei.

## Collector und Adapter

### Collector

Der Collector empfängt Schema-2-Ereignisse über:

- `POST /v1/runs`
- `POST /v1/runs/pi`
- `POST /v1/runs/open-webui`
- `POST /v1/runs/hermes`

Standardmäßig lauscht er auf `127.0.0.1:11435` und – wenn erkannt – zusätzlich
auf dem privaten Docker-Gateway von Open WebUI; scheitert diese Zusatzadresse,
bleibt der Loopback-Collector aktiv. Request-Bodys sind auf 32 KiB, Verbindungen
auf 10 s Socket-Timeout begrenzt. Ein Bearer-Token ist
standardmäßig erforderlich. Für isolierte lokale Tests kann ausnahmsweise
`LLMTOP_COLLECTOR_INSECURE=1` verwendet werden.

Im normalen TUI-Start werden ein lokaler Collector mit zufälligem Token und
– sofern Pi installiert ist – der Pi-Adapter automatisch eingerichtet. Dafür
sind weder Ollama noch Open WebUI erforderlich. Die private Verbindung wird in
`$XDG_STATE_HOME/llmtop/pi-collector.json` gespeichert.

Für einen separat betriebenen oder entfernten Collector kann weiterhin
`.env` verwendet werden:

```bash
cp .env.example .env
# LLMTOP_COLLECTOR_TOKEN in .env setzen
python3 llmtop.py --collector
```

Collector-Fehler stoppen weder Sensoren noch TUI.

#### Hermes Agent

Hermes Agent wird über das native, dependency-freie Plugin unter
`hermes/llmtop-hermes-metrics/` instrumentiert. Die Installation erfolgt
bewusst explizit, setzt den Befehl `hermes` voraus, prüft das Plugin mit
`hermes plugins doctor` und installiert es nach
`~/.hermes/plugins/llmtop-hermes-metrics/`:

```bash
python3 llmtop.py --install-hermes-adapter
```

Danach den laufenden Hermes-Gateway-Prozess einmal kontrolliert neu starten.
Erfasst werden Haupt-, Subagent-, Hilfs- und Wartungsläufe aus CLI, TUI,
Gateway, Cron, ACP und Webhook, soweit Hermes die Observer-Hooks ausliefert.
Gesendet werden ausschließlich normalisierte Laufmetadaten, echte Usage,
Timing- und Zählerwerte. Prompts, Antworten, Tooldaten, Chat-/Sender-IDs,
URLs, Zugangsdaten und Providerfehlertexte verlassen Hermes nicht. Lokale
Hermes-Routen können Energie in Wh liefern; Cloud-Routen zeigen `n/a`.
Der veraltete separate Befehl `hermes-agent` ist nicht instrumentierbar.

## Onboarding und Erkennung

Beim ersten interaktiven TUI-Start sucht llmtop nach Ollama und Open WebUI auf
lokalen Standardports, veröffentlichten Docker-Ports und – wenn lokal nichts
gefunden wurde – begrenzt im privaten LAN. Gefundene URLs werden vorausgewählt.
Für Open WebUI kann der Admin-API-Key verdeckt eingegeben werden; anschließend
wird der Filter automatisch installiert und aktiviert.

**Vorhandene `.env` wird automatisch übernommen:** Enthält die `.env` im
aktuellen Verzeichnis (sonst `$XDG_CONFIG_HOME/llmtop/.env`, ersatzweise
`~/.config/llmtop/.env`) einen `LLMTOP_COLLECTOR_TOKEN`, entfällt das
interaktive Onboarding. `OLLAMA_HOST`, `OPEN_WEBUI_URL`, `OPEN_WEBUI_API_KEY`,
`LLMTOP_COLLECTOR_TOKEN`, `LLMTOP_COLLECTOR_URL` und `LLMTOP_COLLECTOR_BIND`
werden einmalig in die private `config.json` geschrieben. Dadurch läuft das
installierte `llmtop` in jedem Verzeichnis mit demselben Token wie bisher, und
bereits installierte Adapter bleiben gültig. Eine abgeschlossene Konfiguration
wird nie überschrieben; `--reset-setup` löscht sie (liegt noch eine passende `.env` bereit, wird sie
beim nächsten Start erneut übernommen), `o` in der TUI startet das
Onboarding bewusst neu.

```bash
python3 llmtop.py --setup
python3 llmtop.py --discover
```

Die Konfiguration liegt privat unter
`$XDG_STATE_HOME/llmtop/config.json` (sonst `~/.local/state/llmtop/config.json`)
mit Dateirechten `0600`. Umgebungsvariablen und `.env` haben Vorrang. API-Keys
werden nicht geloggt und nicht in History-Dateien gespeichert. Nicht-interaktive
Aufrufe wie `--once` starten kein Onboarding.

### Open WebUI

Der Filter `open_webui/llmtop_run_metrics.py` wird ausschließlich über die
Open-WebUI-API installiert. Benötigt werden Admin-API-Key und Collector-Token;
sie kommen aus Umgebung, `.env` oder der Onboarding-Konfiguration, die URL
ansonsten aus dem Onboarding oder als Standard `http://127.0.0.1:3000`. Für eine
Einrichtung über `.env`:

```dotenv
LLMTOP_COLLECTOR_TOKEN=<langer-zufälliger-wert>
LLMTOP_COLLECTOR_URL=http://127.0.0.1:11435
OPEN_WEBUI_URL=http://127.0.0.1:3000
OPEN_WEBUI_API_KEY=<Open-WebUI-Admin-API-Key>
```

Danach genügt ein normaler TUI-Start:

```bash
python3 llmtop.py
```

Oder die Installation wird explizit ausgelöst:

```bash
python3 llmtop.py --install-open-webui-adapter
```

Der Filter überträgt keine Chatinhalte. Bei Tool-Loops werden die Usage-Werte
des aktuellen Modellaufrufs gegenüber kumulierten Zwischenwerten bevorzugt.

### Pi

`pi/llmtop_run_metrics.ts` ist ein dependency-freier Pi-Adapter. Bei
konfiguriertem Collector und vorhandenem `~/.pi` wird er beim normalen TUI-Start
automatisch nach `~/.pi/agent/extensions/llmtop_run_metrics.ts` kopiert; ist Pi
nicht installiert, legt llmtop dort nichts an.

Nach einem Update:

1. `python3 llmtop.py` starten oder die TUI mit `r` neu laden.
2. In einem bereits laufenden Pi-Prozess `/reload` ausführen oder Pi neu starten.

Der Adapter überträgt nur Quelle, Provider, Session-ID, Modell, UUID,
Zeitstempel und Nutzungsmetriken. Prompts, Antworten, Tooldaten, Sessionpfade
und Zugangsdaten bleiben lokal in Pi.

Claude- und ChatGPT-Modelle werden gleich behandelt. Bei Claude zählt der
Adapter neben normalem Input und Cache-Reads auch neu geschriebene Cache-Blöcke
(`cacheWrite`) zu Prompt und Kontext, weil Anthropic diese nicht im Input meldet.

## Konfiguration und Dateien

Die Kernanwendung benötigt keine Initialisierung. Optionale Einstellungen
kommen aus `.env` oder der Umgebung.

Die `.env` des aktuellen Ordners kann aus einem fremden Projekt stammen. Aus ihr
werden deshalb nur bekannte Schlüssel übernommen: `OLLAMA_HOST`, `OPEN_WEBUI_*`,
`LLMTOP_COLLECTOR_TOKEN`/`_URL`/`_BIND`/`_PORT`, `LLMTOP_OPEN_WEBUI_DB`,
`LLMTOP_GATEWAY_KEY`, `LLMTOP_STRATA_URL`/`_KEY` und die Dateipfade mit Endung
`.jsonl`. Programmpfade (`LLMTOP_CODEX_BIN`, `LLMTOP_STRATA_BIN`) und
`LLMTOP_COLLECTOR_INSECURE` zählen nur aus der Umgebung, Programmpfade zusätzlich
aus der eigenen `~/.config/llmtop/.env`. Ein gespeicherter Open-WebUI-Key wird nur
an die Adresse gesendet, für die er eingegeben wurde.

| Variable | Zweck |
|---|---|
| `OLLAMA_HOST` | Standardadresse des Ollama-Servers; wie bei Ollama gilt ohne `http://` Port 11434, `0.0.0.0` wird als `127.0.0.1` angesprochen |
| `LLMTOP_COLLECTOR_TOKEN` | Bearer-Token für den Collector |
| `LLMTOP_COLLECTOR_URL` | Collector-Adresse; Standard `http://127.0.0.1:11435` |
| `LLMTOP_COLLECTOR_BIND` | Collector-Bind-Adresse |
| `LLMTOP_COLLECTOR_PORT` | Collector-Port |
| `LLMTOP_COLLECTOR_INSECURE` | nur mit Wert `1` tokenlosen lokalen Test erlauben |
| `LLMTOP_HISTORY_FILE` | System-Snapshot-Datei überschreiben |
| `LLMTOP_RUN_FILE` | Live-Run-Datei überschreiben |
| `LLMTOP_RUN_HISTORY_FILE` | Run-History-Datei überschreiben |
| `LLMTOP_BENCH_FILE` | Benchmark-Datei überschreiben |
| `LLMTOP_CODEX_BIN` | Pfad oder Name des Codex-CLI für den Judge (`--bench-judge codex`); gesetzt zählt nur dieser Eintrag, sonst PATH und übliche Orte |
| `LLMTOP_STRATA_URL`, `LLMTOP_STRATA_KEY` | optional: Adresse und Key des Strata-Servers; ohne sie übernimmt llmtop beides vom laufenden `strata launch` |
| `LLMTOP_GATEWAY_KEY` | fester Key des Strata-Gateways; ohne ihn wird ein Key in `strata-gateway.key` angelegt |
| `LLMTOP_STRATA_BIN` | Pfad oder Name des `strata`-CLI; gesetzt zählt nur dieser Eintrag, sonst PATH und übliche Orte |
| `LLMTOP_OPEN_WEBUI_DB` | optionaler lesender Open-WebUI-Datenbank-Fallback |
| `XDG_STATE_HOME` | Basisverzeichnis für llmtop-Zustandsdaten |
| `OPEN_WEBUI_URL` | Open-WebUI-Adresse; wird beim Onboarding automatisch ermittelt |
| `OPEN_WEBUI_API_KEY` | Open-WebUI-Admin-Key; wird beim Onboarding verdeckt abgefragt |

Standardpfade:

```text
$XDG_STATE_HOME/llmtop/history.jsonl
$XDG_STATE_HOME/llmtop/run.jsonl
$XDG_STATE_HOME/llmtop/runs.jsonl
$XDG_STATE_HOME/llmtop/bench.jsonl
$XDG_STATE_HOME/llmtop/pi-collector.json
$XDG_STATE_HOME/llmtop/hermes-collector.json
$XDG_STATE_HOME/llmtop/config.json
$XDG_STATE_HOME/llmtop/llmtop.log       # nur bei --debug im TUI-Modus
```

Ohne `XDG_STATE_HOME` verwendet llmtop `~/.local/state/llmtop/`. Ist
`LLMTOP_HISTORY_FILE` gesetzt, folgen `run.jsonl`, `runs.jsonl`, `bench.jsonl`,
`config.json` und `pi-collector.json` deren Verzeichnis (sofern ohne eigene
Variable); `hermes-collector.json` und `llmtop.log` bleiben unter
`$XDG_STATE_HOME/llmtop/`. Dateien werden
begrenzt, atomar und – soweit von llmtop erstellt – mit privaten Rechten
geschrieben. Die System-Snapshot-History erhält von der TUI höchstens einen Eintrag pro Minute (angehängt, nicht neu geschrieben) und wird beim Überschreiten von 1000 auf 500 Einträge gekürzt; die
Run-History auf 2000 abgeschlossene Runs (jede Benchmark-Anfrage zählt einzeln). Aktive Runs verfallen nach
90 Sekunden ohne Lebenszeichen, abgeschlossene Live-Einträge nach 10 Sekunden;
die dauerhafte Run-History bleibt erhalten.
Neben `run.jsonl`, `runs.jsonl` und `bench.jsonl` liegen leere `*.lock`-Dateien;
sie sperren gleichzeitige Schreibzugriffe mehrerer llmtop-Prozesse (`fcntl.flock`).

## Bekannte Grenzen

- Ollama liefert keine Host-CPU-/GPU-Auslastung; diese Werte stammen vom lokalen
  Linux-System und sind nicht exklusiv einem Modell zuordenbar.
- GPU-Sensoren hängen von Kernel, Treiber, sysfs und Berechtigungen ab.
- Die CPU-%-Anzeige braucht einen Differenzwert: In der TUI steht im ersten
  Frame `n/a`, `--once` misst dafür eine Sekunde.
- Ein langsames Ollama verzögert nur den Modellstatus (eigener Thread); ein
  langsames `nvidia-smi` verzögert dagegen die übrigen Sensorwerte bis zu seinem
  Timeout.
- Für Modellkarten gibt es keinen Scrollmodus; passen sie nicht, nennt die TUI
  die Anzahl der ausgeblendeten Modelle.
- Run-History und System-History enthalten keine Prompts oder vollständigen
  Modellantworten; nur `bench.jsonl` speichert gekürzte Antworten auf die festen
  Benchmark-Aufgaben.
- Benchmark-Ergebnisse gelten nur für die eigene Hardware, Ollama-Version und
  `suite_id`. Der Faktenanteil ist klein und ersetzt keine öffentlichen
  Benchmarks; Thinking-Modelle können ihr Ausgabelimit beim Nachdenken
  aufbrauchen und erhalten dann 0 Punkte. Ein Judge ist selbst ein Modell und
  kann irren; ein CLI-Judge (`codex`) ist extern, nicht auf Temperatur 0 festlegbar
  und verbraucht Kontingent des CLI-Tarifs. Die Code-Sandbox begrenzt Ressourcen und
  trennt das Netzwerk ab, wo das System es erlaubt (Python ab 3.12 und freie Benutzer-Namensräume);
  das Dateisystem isoliert sie nicht.
- Der Datenbank-Fallback für Open WebUI ergänzt nur eindeutig zuordenbare Werte.

## Projektstruktur

| Datei | Zweck |
|---|---|
| `llmtop.py` | CLI, TUI-Start und `--once` |
| `llmtop_sources.py` | Ollama-, CPU-, RAM- und GPU-Quellen |
| `llmtop_metrics.py` | Run-Schema, Collector und History |
| `llmtop_adapters.py` | Onboarding, Diensterkennung sowie Installation der Open-WebUI-, Pi- und Hermes-Adapter |
| `llmtop_tui.py` | curses-Rendering und Sampler (Sensor- und Ollama-Thread) |
| `llmtop_bench.py` | Benchmark: Aufgabenkatalog, Prüfer, Runner, Judge, Textbericht und curses-Ansicht |
| `llmtop_strata.py` | Strata-Anbindung: CLI-Erkennung von Adresse und Key, Modellwechsel über Presets, Gateway für Open WebUI (`--strata-gateway`) |
| `llmtop_web.py` | lokale Weboberfläche (`--web`): HTTP-Server, JSON-API und eingebettete Seite |
| `open_webui/llmtop_run_metrics.py` | Open-WebUI-Filter (Test: `open_webui/test_llmtop_run_metrics.py`) |
| `pi/llmtop_run_metrics.ts` | Pi-Adapter |
| `hermes/llmtop-hermes-metrics/` | natives Hermes-Plugin (`plugin.yaml`, `__init__.py`) |
| `test_llmtop.py` | Testsuite (nur Standardbibliothek, ohne pytest) |
| `status.md` | aktueller Projektstand und Grenzen |
| `version.md` | Versionsschema, Changelog und Release-Checkliste |
| `AGENTS.md` | Arbeitsregeln für Mitwirkende und Coding-Agenten |
| `plan/` | Planungs- und Analysedokumente der einzelnen Versionen |
| `assets/` | Logo und Beispiel-Screenshot |
| `packaging/build_deb.sh` | baut das Debian-Paket `llmtop_<Version>_all.deb` |
| `packaging/llmtop-tui.desktop`, `packaging/llmtop-web.desktop`, `packaging/llmtop.svg` | Starter und Symbol für das Anwendungsmenü (im Paket unter `/usr/share/applications` und `/usr/share/icons/hicolor/scalable/apps`) |
| `.env.example` | Beispielkonfiguration |

## Prüfen

Die kleinsten Projektprüfungen sind:

```bash
python3 -m py_compile llmtop.py llmtop_sources.py llmtop_metrics.py llmtop_adapters.py llmtop_tui.py llmtop_bench.py llmtop_strata.py llmtop_web.py
python3 llmtop.py --version
python3 llmtop.py --once
python3 llmtop.py --once --no-nvidia
python3 test_llmtop.py
python3 open_webui/test_llmtop_run_metrics.py
sh packaging/build_deb.sh            # optional, benötigt dpkg-deb
```

Die maßgebliche Versionsnummer steht in `VERSION` in `llmtop.py`. Bei einem
Release werden `README.md`, `status.md` und `version.md` synchron gehalten.
