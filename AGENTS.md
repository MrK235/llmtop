# AGENTS.md — llmtop

## Das Projekt

`llmtop` ist eine kleine Python-Terminalanwendung mit `llmtop.py` als Einstieg sowie sieben Kernmodulen für Quellen, Metriken, Adapter, curses-TUI, Benchmark, Strata-Anbindung und Weboberfläche. Sie zeigt über die Ollama-API den Status des geladenen Modells sowie CPU-, RAM-, GPU- und VRAM-Sensoren und bietet `--once`, lokalen Collector, Adapter für Open WebUI, Pi und Hermes Agent sowie einen Benchmark für lokale Ollama-Modelle (`--bench`) und eine lokale Weboberfläche (`--web`).

**Leitprinzip:** Einfachheit durch Standardbibliothek allein — kein pip, keine System-Packages, keine vom Nutzer zu pflegenden Konfigurationsdateien neben `.env` (die vom Onboarding selbst geschriebene `config.json` unter `$XDG_STATE_HOME/llmtop/` ist Zustand, keine Nutzerkonfiguration). Ausgeführt auf jedem Linux out of the box.

## 1. Grundsätze

### Ausrichtung und Ziele
- **Kleine Kernmodule:** `llmtop.py`, `llmtop_sources.py`, `llmtop_metrics.py`, `llmtop_adapters.py`, `llmtop_tui.py`, `llmtop_bench.py`, `llmtop_strata.py` und `llmtop_web.py` sind die Quellcodedateien im Projektstamm. Keine weitere Aufspaltung ohne konkreten Bedarf.
- **Nur Standardbibliothek:** Keine Pip-Abhängigkeiten, keine System-Packages. Sensoren kommen von `/proc`, sysfs oder dem lokalen Binary `nvidia-smi`; weitere externe Aufrufe siehe §2.
- **Out-of-the-box auf Linux:** Das Projekt läuft ohne Vorinstallation oder Konfiguration außer optionaler `.env` für Collector und Open-WebUI-Adapter. Es muss keine Installation oder Initialisierung stattfinden.
- **Fehler-tolerant:** Sensoren greifen kettenbasierte Fallbacks (nvidia-smi → sysfs) zurück; fehlende Hardware wird als `n/a` angezeigt statt zu crashen.

### Architektur-Entscheidungen
- `llmtop_sources.py` enthält Sensoren und Ollama-Zugriffe, `llmtop_metrics.py` Run-Schema, History und Collector, `llmtop_adapters.py` Onboarding, Diensterkennung und Adapter-Installation (importiert `llmtop_metrics`, nie umgekehrt), `llmtop_tui.py` ausschließlich curses-Rendering und Sampler der Haupt-TUI (importiert `llmtop_strata.collect_strata` für laufende Strata-Modelle); `llmtop_bench.py` Aufgabenkatalog, Prüfer, Runner, Judge-Quellen (Ollama-Modell oder Agent-CLI), Auswertung, Textausgabe und die eigene curses-Ansicht des Benchmarks (importiert `llmtop_metrics`, `llmtop_sources` und für Farben `llmtop_tui`, nie umgekehrt); `llmtop_strata.py` Strata-Erkennung über das strata-CLI, Messung laufender Strata-Modelle (`collect_strata`: `/proc` und `nvidia-smi --query-compute-apps` je Prozess, höchstens alle 5 s `launch --status`), Modellwechsel über Presets und das OpenAI-kompatible Gateway für Open WebUI (importiert nur `llmtop_metrics` und `llmtop_sources`; `llmtop_bench` importiert es für das Strata-Backend, nie umgekehrt); `llmtop_web.py` lokaler HTTP-Server, JSON-API und eingebettete Seite der Weboberfläche (importiert `llmtop_bench`, `llmtop_metrics`, `llmtop_sources` sowie für Live-Runs und History-Gruppierung `llmtop_tui`, nie umgekehrt); `llmtop.py` bleibt CLI-Einstieg.
- `packaging/build_deb.sh` baut das Debian-Paket aus dem Arbeitsbaum (nur `dpkg-deb`); es enthält ausschließlich Projektdateien, keine Abhängigkeiten außer `python3`. Bei neuen Quelldateien das Skript mit anpassen. Starter (`packaging/llmtop-tui.desktop`, `packaging/llmtop-web.desktop`) und Symbol (`packaging/llmtop.svg`) für das Anwendungsmenü liegen ebenfalls in `packaging/` und kommen ins Paket.
- Die Verzeichnisse `open_webui/` (Filteradapter `llmtop_run_metrics.py`), `pi/` (`llmtop_run_metrics.ts`) und `hermes/` (Plugin `llmtop-hermes-metrics`) sind reine Verteilungsschichten. Alle Adapter senden dasselbe Schema 2 über den Collector; sie sind nicht Teil der Kernmodule.
- Sensoren greifen auf Systemressourcen zurück: `/proc/stat` (CPU), `/proc/meminfo` und cgroup (RAM), sysfs/hwmon oder `nvidia-smi` (GPU/VRAM/Power), powercap/RAPL, hwmon oder TCC per D-Bus (CPU-Power). `loadavg()` (`/proc/loadavg`) existiert, wird derzeit aber nicht angezeigt.
- Collector, History und Benchmark nutzen getrennte, begrenzte JSONL-Dateien unter `$XDG_STATE_HOME/llmtop/` (`bench.jsonl` für den Benchmark). Lesen-Ändern-Ersetzen läuft unter `run_file_lock()` (Threadsperre plus `fcntl.flock` auf `<datei>.lock`); neue Schreibpfade auf diese Dateien müssen sie ebenfalls verwenden.

## 2. Arbeitsweise mit diesem Projekt

### Änderungen an den Kernmodulen
- Fachgrenzen beibehalten: Quellen in `llmtop_sources.py`, Runmetriken und Collector in `llmtop_metrics.py`, Adapter und Onboarding in `llmtop_adapters.py`, curses der Haupt-TUI in `llmtop_tui.py`, Benchmark samt eigener Ansicht in `llmtop_bench.py`, CLI in `llmtop.py`.
- Alle neuen Sensoren und Funktionen müssen die Standardbibliothek einhalten. Kein `subprocess` für neue externe Tools außer wo bereits etabliert: `nvidia-smi`, `docker` (Diensterkennung, Open-WebUI-Gateway, Ollama-Konfiguration lesen), `hermes` (Plugin-Prüfung und -Aktivierung), `busctl` beziehungsweise ersatzweise `dbus-send` (TCC-CPU-Power), `sudo` (RAPL-Helper), `strata` (Erkennung von Adresse und Key des laufenden Strata-Servers über `launch --status --output json`, `launch --show-key --preset NAME` und `launch --list-presets --output json`; zusätzlich Modellwechsel für Benchmark und Gateway: `launch --preset NAME --plan` (Download-Prüfung, nie stilles Nachladen) und `launch --preset NAME --restart --yes --no-tui`, nur auf ausdrückliche Wahl des Strata-Backends, mit Wiederherstellung des vorher laufenden Starts; Fundort über `LLMTOP_STRATA_BIN`, `PATH` und übliche Orte, eigene Prozessgruppe, 5 s Timeout, Ergebnis nur im Arbeitsspeicher, Key nie loggen oder speichern), `codex` (optionale Judge-Quelle des Benchmarks: `--version`, `exec --help`, `login status`, `exec`; Fundort über `LLMTOP_CODEX_BIN`, `PATH` und übliche Orte, eigene Prozessgruppe, Timeout, nie ohne ausdrückliche Wahl) und `webbrowser` (Standardbibliothek, öffnet mit `--web --web-open` die Weboberfläche im Standardbrowser; Fehler folgenlos) und `sys.executable` (RAPL-Helper sowie begrenzter Python-Prozess für die Code-Aufgaben des Benchmarks; abschaltbar mit `--bench-no-exec`). Der Neustart per Taste `r` ersetzt den Prozess mit `os.execv`. Jeder Aufruf braucht Timeout und Fallback; fehlende Tools dürfen nie zum Abbruch führen.
- Bestehende CLI-Optionen, Tastatürkürzel und Exit-Codes nur erweitern, nicht umbenennen oder löschen.
- Status nie nur über Farbe zeigen (`●` läuft, `○` nicht eingerichtet, `✗` Fehler; VRAM `#`, RAM `·`).
- Farbschema (Cyan Struktur, abgestufte Auslastungsfarben, Grün/Gelb/Rot für Temperatur und Status) und Balkengeometrie konsistent halten.

### Neue Features — Richtlinien
- Jede neue Option muss dokumentiert werden (`README.md`, `--version`-Hilfe).
- Neue Sensoren brauchen eine Fallback-Kette mit mindestens sysfs-Absicherung.
- History- und Collector-Erweiterungen müssen datensparsam bleiben (keine Prompts, keine vollständigen Modellantworten). Einzige Ausnahme: `bench.jsonl` speichert die auf 2 000 Zeichen gekürzten Antworten auf die festen Benchmark-Aufgaben (keine Nutzerprompts); die Run-History bleibt auch für Bench-Runs inhaltsfrei. Ein CLI-Judge schickt diese gekürzten Antworten an einen externen Dienst; das geschieht nur nach ausdrücklicher Wahl (`--bench-judge codex`, Auswahl in TUI oder Weboberfläche) und wird in jeder Ansicht als „extern“ gekennzeichnet.
- Mindest-Terminalgröße 40×18 nie unterschreiten.

### Validierung vor jeder Änderung
1. Vor Arbeitsbeginn `git status --short`, aktuellen Branch und vorhandene Tags prüfen.
2. Bestehende, nicht zur Aufgabe gehörende Änderungen weder überschreiben noch zurücksetzen.
3. `python3 -m py_compile llmtop.py` → keine Syntaxfehler.
4. `python3 llmtop.py --once` und `--once --no-nvidia` → fehlerfrei auf beiden Pfaden.
5. `llmtop.py --version` zeigt die korrekte Versionsnummer mit Exit 0.
6. `python3 test_llmtop.py` → alle Tests bestanden (Exit 0); kein pytest nötig. Tests, die durch eine Änderung veralten, im selben Schritt anpassen.

### Dokumentation
- Bei jeder funktionalen Änderung: `VERSION` (in `llmtop.py`), `README.md`, `status.md` und `version.md` synchronisieren. Den Änderungsverlauf nur in `version.md` führen; `status.md` nur anpassen, wenn sich aktueller Stand oder bekannte Grenzen ändern.
- Neue Sensoren in `README.md → Angezeigte Werte` dokumentieren.
- Bekannte Grenzen in `status.md` dokumentieren, nicht Code als Workaround verbergen.

## 3. Was NICHT geändert wird (ohne expliziten Auftrag)

- Keine neuen Dateien im Projektstamm außer den Python-Quelldateien (`llmtop_bench.py` und `llmtop_strata.py` sind davon), `test_llmtop.py` und den Dokumenten (`README.md`, `status.md`, `version.md`, `AGENTS.md`).
- Keine pip-Installationen oder neue System-Packages.
- Keine Konverter, keine Umstellung auf andere Ausgabeformate neben TUI, `--once` und Weboberfläche (`--web`).
- Keine Änderungen an der sourceset-Kette (nvidia-smi → sysfs), bestehenden Exit-Codes, Tastaturbefehlen oder Refresh-Grenzen (0.2–60 s).
- Keine destruktiven Git-Befehle wie `reset --hard`, `clean`, erzwungenes Checkout oder Rebase ohne ausdrücklichen Auftrag.
- Commits, Tags, Branchwechsel und Releases nur nach ausdrücklicher Freigabe; lesende Git-Befehle und `git diff` gehören zum normalen Arbeitsablauf.

## 4. Testing

### Minimaltests (im Scratch-Verzeichnis)
Die vorhandene Suite läuft mit `python3 test_llmtop.py` (nur Standardbibliothek, Dateizugriffe in temporären Verzeichnissen); der Open-WebUI-Adapter hat `open_webui/test_llmtop_run_metrics.py`. Ad-hoc-Tests und Mock-Ollama-Ergebnisse über Pipes laufen im Scratch-Verzeichnis (`/tmp/pi/...`). Neue Testfälle gehören in die bestehende Datei, keine weiteren Testdateien im Projektverzeichnis.

### Bekannte Randfälle — nicht ändern, nur kennen
- CPU-Wert zeigt im ersten TUI-Frame `n/a` (Differenzmessung); `--once` misst dafür eine Sekunde.
- Der Ollama-Aufruf läuft im eigenen Thread `llmtop-ollama`; ein langsames Ollama verzögert nur den Modellstatus. Ein langsames `nvidia-smi` verzögert weiterhin den Sensor-Sampler (bekannt).
- Viele geladene Modelle schieben Teile der TUI aus dem Terminalfenster.
- `--once` ohne funktionierende Ollama-Verbindung zeigt Sensorwerte, aber keinen Modellstatus.

## 5. Collector und History

### Collector
- Token-geschützter lokaler HTTP-Server. Default `127.0.0.1:11435`.
- Empfängt Schema-2-Events über `POST /v1/runs`; speichert begrenzte, datensparsame Runs in JSONL.
- Schlägt der Collector fehl, bricht die Anwendung nicht ab — Sensoren und TUI funktionieren unverändert weiter.

### History
- Path: `$XDG_STATE_HOME/llmtop/history.jsonl` (fallback `~/.local/state/llmtop/history.jsonl`).
- Begrenzte JSONL-Snapshots mit UTC-Zeitstempeln; Anhängen unter `run_file_lock()`, Kürzen atomar.
- Alte Zeilen werden beim Überschreiten der Maximalgröße automatisch abgeschnitten.

## 6. Versions- und Git-Management

### GitHub-Nutzung
- Das öffentliche GitHub-Repository ist `git@github.com:MrK235/llmtop.git`.
- Der Standard-Remote heißt `origin`; der Hauptbranch ist `master`.
- Der Zugriff erfolgt global über SSH, bevorzugt mit `~/.ssh/github_llmtop_ed25519` und einem entsprechenden `Host github.com`-Eintrag in `~/.ssh/config`.
- Zugangsdaten, private Schlüssel und Tokens niemals ins Repository übernehmen. GitHub-Zugriff mit `ssh -T git@github.com` prüfen.
- Änderungen werden erst nach Prüfung committed und anschließend mit `git push` zu `origin/master` übertragen.
- `backup/` bleibt ein lokaler Arbeitsordner und wird über `.gitignore` ausgeschlossen. `plan/` wird dagegen versioniert und nach Änderungen mit committed.

- Git ist die verbindliche Grundlage für nachvollziehbare Projektstände und Vergleiche zwischen Versionen.
- Vor Änderungen den Ausgangsstand mit `git status --short`, `git branch --show-current` und passenden Tags prüfen.
- Nach Änderungen `git diff --check`, einen gezielten `git diff` und die vorgeschriebenen Tests ausführen.
- Semantische Versionierung (`MAJOR.MINOR.PATCH`) in `llmtop.py`, `version.md` und `README.md` synchronisieren.
- Standardmäßig nur den Patchstand erhöhen, auch bei kleinen Anzeige- oder Bedienverbesserungen. Einen Minor- oder Major-Sprung nur auf ausdrücklichen Benutzerwunsch verwenden.
- Jeder vollständig implementierte und erfolgreich geprüfte Versionsstand mit erhöhter `VERSION` wird zum Abschluss der Aufgabe als Git-Commit gesichert; dafür ist keine zusätzliche Freigabe erforderlich.
- Tags und Releases (`vX.Y.Z`) weiterhin nur nach ausdrücklicher Freigabe erstellen.
- Unfertige Arbeitsstände oder Änderungen ohne Versionsanhebung nicht eigenmächtig committen; ohne Freigabe nur Änderungen und Prüfresultate zusammenfassen.
- `PATCH`: Standard für normale Fehlerkorrekturen und kleine Erweiterungen.
- `MINOR`: nur auf ausdrücklichen Wunsch für einen größeren, abwärtskompatiblen Funktionsstand.
- `MAJOR`: nur auf ausdrücklichen Wunsch für inkompatible Änderungen.

---

**Zusammenfassung in drei Zeilen:**
Acht kleine Quelldateien, nur Standardbibliothek, läuft ohne Setup auf jedem aktuellen Linux. Keine Pip-, keine Systempaketinstallationen, keine Konfiguration außer optionaler `.env`. Alle Sensoren mit sysfs-Fallback.
