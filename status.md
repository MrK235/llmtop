# status.md — llmtop

**Version 2.5.45** · Stand 22.12.2026 · Diese Datei beschreibt nur den aktuellen Stand und die bekannten Grenzen; der Änderungsverlauf steht ausschließlich in `version.md`.

## Aktueller Stand

`llmtop --web` stellt Monitor, Run-History, Benchmark und Ollama-Verwaltung als lokale
Weboberfläche bereit (`llmtop_web.py`, Standard `127.0.0.1:11436`). Die Seite ist
eingebettet und lädt keine externen Ressourcen. Der Server prüft den
`Host`-Header und verlangt für Benchmark-Start und -Abbruch ein zufälliges
Sitzungstoken; mit `--web-bind 0.0.0.0` gibt es keine Anmeldung, der `Host`-Header muss aber eine IP-Adresse, der eigene Rechnername oder ein mit `--web-allow-host` freigegebener Name sein. Der Monitor zeigt
nur aktuelle Daten (Status, aktueller Run mit Live-Graphen, Modelle, Verlauf);
Token-Verläufe gibt es nur bei Quellen, die Tokens live melden. Benchmarks aus
der Weboberfläche können die Modellparameter anpassen (eigene Suite-ID); die
CLI `--bench` und die Bench-TUI nutzen weiter die festen Standardwerte. Die Run-History
der Weboberfläche gruppiert über dieselben Funktionen wie die TUI (Open WebUI
nach Chat-ID, Pi/Hermes nach Session beziehungsweise Lineage). Je Server läuft
höchstens ein Benchmark; ein gleichzeitig in der TUI oder per `--bench`
gestarteter Benchmark wird nicht verhindert und verfälscht beide Messungen. Die
Oberfläche wurde gegen einen Mock-Ollama mit Chromium geprüft (hell, dunkel,
390 px Breite); ein Lauf mit echten Modellen steht noch aus.

`llmtop --bench` führt einen festen, versionierten Aufgabenkatalog (10 Kategorien,
`quick` 9, `full` 19 und `hard` 30 schwere Aufgaben mit Teilpunkten; Suite v2) sequenziell gegen ausgewählte lokale Ollama-
Modelle aus. Alle Modelle erhalten dieselben Anfragen und Optionen; die
`suite_id` hält fest, welche Ergebnisse vergleichbar sind. Erfasst werden
Kaltstart, TTFT, Prefill- und Decode-Rate, Energie je Quelle, VRAM-Anteil und
-Spitze, Auslastung und Temperatur. Deterministische Prüfer bewerten jede
Aufgabe mit 0 bis 1; ein optionaler Judge (Ollama-Modell oder lokal installiertes Codex CLI) bewertet offene Aufgaben
getrennt von der Qualität. Die Ansicht (Auswahl, Lauf, Ergebnis mit Overlay und
Vergleich) läuft in `llmtop_bench.py` ab 40×18 und ist auch aus der Haupt-TUI
per Taste `b` erreichbar (`q` kehrt zurück, der Collector läuft weiter); ohne
Terminal oder mit `--once`
gibt der Textmodus denselben Bericht aus. Sitzungen stehen begrenzt in
`bench.jsonl`; Bench-Runs erscheinen inhaltsfrei in der Run-History. Der
Benchmark wurde bisher gegen einen Mock-Ollama und in einem Pseudo-Terminal
geprüft; ein Lauf mit echten Modellen und Energiequellen steht noch aus.

Open-WebUI-Runs übernehmen beim Start den letzten bekannten Kontext derselben
Chat-/Session-ID. Liegt im Request bereits ein neuer expliziter
Session-/Usage-Kontextzähler vor, ersetzt er den alten Wert unmittelbar vor dem
Provider-Stream. Der Collector ergänzt den letzten Kontext auch nach einem
Adapter-Neustart aus der History. Aktive Dauern werden in der TUI aus der
Startzeit fortgeschrieben und vom Adapter sekündlich aktualisiert. Pro WebUI-
Chat erscheint nur der neueste aktive beziehungsweise finale Run. Ohne
vorherigen Wert bleibt der Start `n/a`; Textlängen werden nicht geschätzt.

Hermes/custom-Runs verwenden in Quelle und History den bekannten Modellnamen aus den Hermes-Metadaten statt nur `custom`. Hermes Agent wird ausschließlich über das explizit installierte native Plugin
`hermes/llmtop-hermes-metrics/` instrumentiert. Der Collector akzeptiert dafür
`POST /v1/runs/hermes` und aktualisiert die private Laufzeitdatei
`hermes-collector.json`; ein laufender Gateway-Prozess benötigt nach einer
Plugin-Aktualisierung einen kontrollierten Neustart. Das Plugin sendet nur
normalisierte IDs, Provider-/Modellmetadaten, echte Usage, Timing- und
Zählerwerte. Inhalte, Tooldaten, URLs, Zugangsdaten und Providerfehlertexte
werden weder übertragen noch gespeichert. Hermes-Lineage gruppiert nach
`lineage_id`; lokale Ausführung kann Energie messen, Remote-Ausführung nicht.
Der Legacy-Befehl `hermes-agent` bietet keine native Plugin-Schnittstelle und
bleibt daher außerhalb der Integration.

Beim normalen TUI-Start wird beim ersten Lauf ein Onboarding mit Discovery für
lokale Standardports, veröffentlichte Docker-Ports und begrenzte private
LAN-Nachbarn ausgeführt. Gefundene Ollama- und Open-WebUI-Instanzen werden
vorausgewählt; der Open-WebUI-Admin-Key wird verdeckt abgefragt. Die private
Konfiguration liegt unter `$XDG_STATE_HOME/llmtop/config.json`. Der lokale
Collector wird bei Bedarf automatisch mit zufälligem Token gestartet und kann
für ein ausgewähltes LAN-Ziel an eine lokale private Adresse gebunden werden.
Pi- und Open-WebUI-Adapter bleiben voneinander und von Ollama unabhängig.
Eine vorhandene `.env` mit `LLMTOP_COLLECTOR_TOKEN` (aktuelles Verzeichnis oder
`$XDG_CONFIG_HOME/llmtop/.env`, ersatzweise `~/.config/llmtop/.env`) wird beim
Erststart ohne Rückfrage in `config.json` übernommen. Nicht-interaktive Modi
starten kein Onboarding. Der Pi-Adapter wird nur bei vorhandenem `~/.pi`
eingerichtet.

`llmtop.py` ist der Programmeinstieg einer Python-Standardbibliotheks-Anwendung
mit curses-TUI und `--once`-Ausgabe. Die Datenerfassung liegt in
`llmtop_sources.py`, Run-Metriken, History und Collector in `llmtop_metrics.py`,
Onboarding, Diensterkennung und Adapter-Installation in `llmtop_adapters.py`,
Rendering und TUI-Sampler in `llmtop_tui.py` sowie der Benchmark mit eigener
Ansicht in `llmtop_bench.py`. Die TUI zeigt die Bereiche
System, GPU, geladene Modelle, aktuelle Runs und History in dieser Reihenfolge. CPU, RAM, GPU, VRAM und Power verwenden
konsistente Balken, Abstände und eine globale Farbsyntax. Die Sensorquellen
werden herstellerübergreifend zusammengeführt: mehrere DRM-GPUs bleiben
sichtbar, NVIDIA wird per PCI-Bus-ID mit sysfs abgeglichen, AMD nutzt amdgpu-
sysfs, Intel i915/xe bekannte GT-Dateien und Temperaturen/Power werden über
zugeordnete hwmon-Geräte ergänzt. Intel-iGPUs ohne `gt_busy_percent` erhalten eine genäherte Auslastung aus `rc6_residency_ms` (ungeprüft an echter Intel-Hardware); Temperatur, Power und VRAM bleiben dort meist `n/a`. Fehlende Einzelwerte bleiben `n/a`; eine
Power-Prozentanzeige wird nur bei echter gemeldeter Leistungsgrenze berechnet. Struktur ist Cyan,
Statuswerte und Temperaturen verwenden Grün/Gelb/Rot, Sekundärinfos sind
gedimmt. Auslastungsbalken verwenden Grün unter 30 %, Amber von 30 bis 59 %,
Orange von 60 bis 90 % und Rot über 90 %. Balkenklammern sind außerhalb der
History normal cyan; der History-Kontext bleibt statusgrau und übernimmt bei
aktiver Cursorzeile deren durchgehende Hervorhebung. Ollama-Modelle zeigen einen geteilten Speicherbalken im gleichen
Raster wie die Sensoren: GPU/VRAM ist Grün oberhalb 55 %, Gelb bei 45–55 %
und Rot darunter; CPU/RAM bleibt gedimmt grau. Der VRAM-Anteil verwendet `#`, der RAM-Anteil `·`;
Strata-Modelle sind neutral cyan, weil ihre Aufteilung gewollt ist.
CPU-Power wird zuerst aus dem Powerwert der AMD-APU, danach
über eindeutig zugeordnete CPU-hwmon-Geräte und optional TUXEDO Control Center
per lesendem D-Bus-Fallback gemessen; RAPL bleibt die letzte direkte Instanz.
Der APU-Wert wird als CPU-Leistung verwendet und bei
vorhandener CPU-Power nicht zusätzlich unter der GPU dargestellt. Andere
vorhandene GPU-Powerwerte werden weiterhin angezeigt. Fehlende Berechtigungen oder Zählerstände bleiben als `n/a` sichtbar. History speichert begrenzte,
datensparsame JSONL-Snapshots mit UTC-Zeitstempeln. Die Run-History hält bis zu 2000 abgeschlossene Runs als scrollbare und sortierbare Tabelle vor; instrumentierte Runs enthalten optional Kontexttoken und Kontextlimit. Die TUI gruppiert diese Anzeige quellengetrennt nach Session-, Chat- oder Message-ID, lässt Gruppen per Cursor aufklappen und zeigt beim Aufklappen weiterhin jeden einzelnen Run.
Aktive Run-Metriken können über einen token-geschützten lokalen HTTP-Collector
(`POST /v1/runs`) geliefert werden. Er verwaltet mehrere parallele Runs,
dedupliziert finale Einträge nach Quelle und Run-ID und zeigt die Quelle in TUI
und Historie. Schema-1-JSONL bleibt als `legacy` lesbar. Zusätzlich instrumentieren `--chat` und `--generate` eigene direkte
Ollama-Aufrufe ohne Reverse Proxy und schreiben einen finalen Run pro Aufruf in
eine getrennte, begrenzte JSONL-Historie. Während des Streamings steht
jede Sekunde ein aus dem Stream geschätzter Zwischenstand (`~`) in der Live-Datei; die
gespeicherten Tokenmetriken stammen aus dem finalen `done`-Objekt. Gleichzeitige Schreibzugriffe mehrerer llmtop-Prozesse auf
`run.jsonl`, `runs.jsonl` und `bench.jsonl` werden per `fcntl.flock` serialisiert.
Für die TUI gilt eine Mindestgröße von 40×18. Unter 26 Zeilen verwendet sie eine
kompakte, überlappungsfreie Darstellung mit System- und GPU-Kernwerten,
Modellanzahl, einer Kurzzeile je Run-Quelle und der History-Tabelle; Hilfe und
Detail-Overlay stehen auch dort zur Verfügung.

## Weiterhin bekannte Grenzen

- Strata-Modelle in „Geladene Modelle“: RAM ist die proportionale Größe (Pss) des Prozesses, der auf dem Strata-Port lauscht, samt Kindprozessen (bei einer einzigen Engine zusätzlich deren Prozess); mehrere gleichzeitig laufende Strata-Starts ohne Port-Treffer zeigen `n/a`. Gemappte Experten (`--mmap-experts`) zählen nur mit den tatsächlich geladenen Seiten. Der Kontext ist das Limit des Starts, nicht die aktuelle Füllung.

- Strata-Erkennung: Adresse und Key kommen vom `strata`-CLI (`launch --status`/`--show-key`); ändert Strata diese Aufrufe, greift nur noch die manuelle Einstellung. Läuft der Server noch im Zustand „starting“, ist die Modellliste leer (Hinweis in der Weboberfläche, danach „neu einlesen“). Strata hält ein Modell je Start; Benchmark (Strata-Backend) und Gateway wechseln es über gespeicherte Presets (`launch --preset … --restart`), was Minuten dauert und das GPU-Modell des Nutzers kurzzeitig ersetzt (der Benchmark stellt den vorherigen Start danach wieder her, das Gateway nicht). Ein Start ohne Preset lässt sich nicht wiederherstellen. Das Gateway bedient Chat- und Completion-Anfragen (keine Embeddings, keine Bilder) und beendet vor einem Wechsel laufende Anfragen; sehr lange Wechsel können Client-Zeitlimits (Open WebUI) überschreiten.
- Benchmark-Backend Strata (`--bench-backend strata`): Textmodus, Bench-TUI (`--bench --bench-backend strata`) und Weboberfläche (Modelle beider Quellen in einer Liste, Quelle als Filter, gemischte Läufe möglich; Adresse und Key kommen aus `LLMTOP_STRATA_URL`/`LLMTOP_STRATA_KEY`). Gemischte Läufe: Strata hält sein Modell dauerhaft im VRAM, Ollama-Modelle laufen daneben eventuell teilweise auf der CPU (Sitzungswarnung); gleichnamige Modelle beider Quellen werden in den Ergebnisansichten nicht getrennt. CLI und TUI laufen weiterhin mit genau einem Backend. Die Ergebnisansicht kennzeichnet das Backend noch nicht gesondert (die Sitzung speichert `backend`). Strata hat ein Modell je Server; der Benchmark lädt nichts, daher fehlen Ladezeit und VRAM-Anteil. Die Denkeinstellung (`think`) wird nicht gesendet; Denkmodelle brauchen bei Bedarf `--bench-num-predict`. Fähigkeiten (Werkzeuge) sind unbekannt und werden nicht vorab geprüft. Die Zeiten stammen aus dem `timings`-Feld des Servers; fehlt es, bleiben Tok/s `n/a`.
- Schwierigkeit (Suite v2): Die Aufgaben sind deutlich schwerer, aber weiterhin ein kleiner,
  deutschsprachiger Katalog; die Trennschärfe gegenüber den bisherigen Modellen ist noch
  nicht mit echten Läufen über viele Modelle abgesichert. Ohne Wiederholungen (`--bench-repeat`)
  sind Abstände bis zum Gewicht einer Aufgabe nicht belastbar (Hinweis in der Ergebnisansicht); Kontamination ist nicht ausschließbar. Langkontext bis
  32k Token braucht genug Speicher für das größere Kontextfenster und kann auf
  langsamen Systemen das (verlängerte) Zeitlimit erreichen. Die Werkzeugkette
  übergibt ein Werkzeugergebnis mit `role: tool` und `tool_name`; ältere
  Ollama-Versionen ohne `tool_name` werten es eventuell schlechter aus.

- TUI-Mausbedienung: Solange llmtop Mausereignisse empfängt, markiert das Terminal
  Text nur mit gedrückter Umschalttaste. Terminals ohne Mausunterstützung bleiben
  unverändert per Tastatur bedienbar.

- Ollama-Verwaltung (Weboberfläche): Die Serverkonfiguration ist nur bei lokalem
  Ollama lesbar und nur aus Docker, einem lesbaren Prozess oder systemd-Unit-Dateien;
  ein systemweiter `ollama serve` unter anderem Benutzer ohne Unit-Datei zeigt nur
  Standardwerte. Die Standardwerte stammen aus der Ollama-Dokumentation und können
  je Version abweichen. llmtop ändert die Konfiguration nicht selbst. Ein Abbruch
  eines Downloads greift erst mit der nächsten Fortschrittszeile von Ollama. Mit
  `--web-bind 0.0.0.0` kann jeder im Netz, der die Seite öffnen kann, Modelle löschen. Geprüft gegen
  Ollama 0.40.19 in Docker (Kopieren, Variante, Laden/Entladen eines
  Embedding-Modells, Löschen, fehlgeschlagener Download); ein echter Download
  wurde nicht ausgeführt.

- Benchmark: Ergebnisse gelten nur für die eigene Hardware, Ollama-Version und
  `suite_id`. Der Faktenanteil ist klein; Trainingsdaten-Kontamination ist nicht
  ausschließbar. Thinking-Modelle erhalten automatisch 4096 Tokens Reserve und das doppelte
  Zeitlimit; ein ausdrückliches `--bench-num-predict` gilt unverändert und kann
  beim Nachdenken trotzdem erschöpft werden (Hinweis „Tokenlimit erreicht“).
  `think` kennt nur an/aus; gpt-oss wird bei „aus“ auf `low` gesetzt. Die
  Reserve ändert nicht die Suite-ID, Läufe mit Denkmodellen sind daher nur mit
  Läufen ab 2.5.12 vergleichbar. Der Judge
  ist selbst ein Modell, fließt nicht in die Qualität ein und kann irren.
  Der CLI-Judge (`--bench-judge codex`) ist extern: Aufgabe und gekürzte Antwort gehen
  an den Dienst hinter dem CLI, die Temperatur ist nicht festlegbar (Werte schwanken
  stärker als bei Ollama mit Temperatur 0), und der Agent-Rahmen von Codex kostet rund
  11 000 Eingabe-Tokens je Bewertung. Die Codex-Konfiguration (`config.toml`, eigene
  Provider) wird bewusst ignoriert; nur die Anmeldung zählt. Der Anmeldestatus kommt aus
  `codex login status`, ältere CLIs ohne diesen Befehl gelten als „Anmeldung unbekannt“.
  Weitere Agent-CLIs (Pi, Claude Code) sind nicht angebunden; das Claude-Code-Login der
  Desktop-App ist für eine eigenständige Binary nicht nutzbar.
  Die Code-Sandbox (`-I -S`, Ressourcenlimits) trennt das Netzwerk nur ab Python 3.12 und
  bei erlaubten Benutzer-Namensräumen und isoliert das Dateisystem nicht; gezielt manipulierender Modellcode kann sein Testergebnis im selben
  Prozess weiterhin beeinflussen (höchstens bis zur vollen Punktzahl der Aufgabe); `--bench-no-exec` schaltet die Ausführung ab. Die Energiemessung
  startet je Anfrage einen eigenen Sampler und ist bei sehr kurzen Antworten
  ungenau; Wiederholungen mit `--bench-repeat` mitteln das. Jede Aufgabe belegt
  einen der 2000 Plätze der Run-History.
- Der Kontextbalken verwendet Prompt- plus Ausgabetoken. Das Limit stammt aus `options.num_ctx` oder wird für passende Runs zuverlässig aus `context_length` des aktuell geladenen Modells in `/api/ps` übernommen und in der Run-History nachgetragen. Ein serverseitiger KV-Cache ist nicht separat sichtbar. Wenn der Provider Usage bereits während des Streams liefert, wird der Liveverbrauch aktualisiert; andernfalls bleibt er bis zum Abschluss unbekannt.
- Der README-Screenshot stammt aus Version 2.2.4; ein aktueller Screenshot auf
  realer Hardware steht aus.
- Der Hermes-Adapterstatus wird immer unter `~/.hermes/plugins/` gesucht; ein
  abweichendes Hermes-Verzeichnis wird nicht berücksichtigt.
- Pi-Cloud-Modelle (Claude, ChatGPT) unter „Geladene Modelle“ stammen aus den
  Pi-Runs in `run.jsonl`: Ein Modell erscheint erst nach dem ersten Agentenlauf
  und verschwindet, sobald der letzte Abschluss abläuft. Ein reiner
  Modellwechsel in Pi ohne Anfrage wird nicht gemeldet. Ein Ollama-Provider mit
  eigenem Namen gilt nur als lokal, wenn sein Modell gerade in `/api/ps` steht.
- GPU-Auslastung ist geräteweit und nicht exklusiv Ollama zurechenbar.
- Strata antwortet auch bei Temperatur 0 und festem Seed nicht immer gleich: Dieselbe Logikaufgabe
  ergab in vier Läufen 27, 100, 0 und 0 Punkte (Ursache offen). Für Vergleiche mit Strata sind
  Wiederholungen nötig.
- Ist die Speichermeldung von Ollama unplausibel, ist die Gesamtgröße aus der Modelldatei geschätzt
  (ohne Kontext); der VRAM-Anteil ist dann ein Näherungswert.
- Live-Token von `--chat`, `--generate` und Benchmark sind geschätzt (Zahl der Stream-Stücke, mindestens
  ein Token je vier Zeichen) und können vor allem bei Strata deutlich abweichen.
- Untätige NVIDIA-Karte: Beginnt genau in der Abfragepause (höchstens 20 s, bevor die Karte
  einschläft) eine Last, erscheint sie erst mit der nächsten Messung. Schlafende Karten zeigen
  keine Temperatur, Leistung und VRAM-Belegung.
- NVIDIA-SMI und sysfs werden nacheinander als ergänzende Quellen abgefragt und über
  PCI-Bus-ID beziehungsweise Hersteller-Reihenfolge zusammengeführt. Sehr alte
  NVIDIA-Treiber ohne `pci.bus_id` können bei mehreren identischen Karten nur
  best-effort zugeordnet werden.
- Für Modellkarten gibt es keinen Scroll-Modus. Passen sie nicht vollständig
  in den verfügbaren Bereich, zeigt die TUI ihre Anzahl als ausgeblendet an;
  die Run-History ist unabhängig davon scrollbar.
- Power-Limits sind nur verfügbar, wenn die jeweilige Quelle sie meldet.
- Die TUI zeigt während einer langsamen Quelle den letzten vollständigen
  Snapshot. Die Ollama-Abfrage läuft seit 2.3.94 in einem eigenen Thread; der
  Sensor-Sampler wartet weiterhin auf den jeweiligen `nvidia-smi`-Timeout.
- Der direkte Client-Modus instrumentiert nur Aufrufe, die über `llmtop` selbst
  erfolgen; fremde Ollama-Clients bleiben ohne Adapter unsichtbar.
- Der Open-WebUI-Adapter wird mit `--install-open-webui-adapter` per Admin-API
  installiert, konfiguriert und global aktiviert. Dafür werden Admin-API-Key und
  Collector-Token benötigt (Umgebung, `.env` oder Onboarding-Konfiguration); die
  URL fällt ohne Angabe auf `http://127.0.0.1:3000` zurück.
- Die Tok/s-Zahl einer History-Gruppe stammt vom repräsentativen Run. Hat dieser
  weder `eval_duration_s` noch `total_duration_s` (Dauer nur aus Start und Ende
  ableitbar), wird die Rate gegen die summierte Gruppendauer berechnet.
