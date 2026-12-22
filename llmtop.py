#!/usr/bin/env python3
"""llmtop - LLM Terminal Monitor für Ollama."""
import argparse
import json
import logging
import math
from logging.handlers import RotatingFileHandler
import os
import subprocess
import sys
import urllib.error
from datetime import datetime

VERSION = "2.5.43"  # Single Source of Truth; History in version.md
PIXEL_ICON = ("╔══════╗", "║ >▞_  ║", "║  LLM ║", "╚══════╝")  # Terminal-Prompt und LLM als quadratisches Logo.
DEFAULT_HOST = "http://localhost:11434"


class PrivateRotatingFileHandler(RotatingFileHandler):
    """Rotierender Handler mit privaten Dateirechten."""

    def _open(self):
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


def configure_logging(debug=False, log_file=None, tui=False):
    """Konfiguriert Diagnose-Logging ohne die curses-TUI zu überschreiben."""
    level = logging.DEBUG if debug else logging.WARNING
    if tui and debug and not log_file:
        state_home = os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state"))
        log_file = os.path.join(state_home, "llmtop", "llmtop.log")
    if log_file:
        path = os.path.abspath(os.path.expanduser(log_file))
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        handler = PrivateRotatingFileHandler(
            path, maxBytes=1_048_576, backupCount=3, encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        handlers = [handler]
    elif tui:
        handlers = [logging.NullHandler()]
    else:
        handlers = [logging.StreamHandler()]
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=handlers,
        force=True,
    )


def snapshot_lines(host, use_nvidia, cpu_measure=1.0):
    """Erstellt einen einmaligen, vollstaendigen Snapshot ohne curses."""
    from llmtop_metrics import (backfill_context_limits, collector_config, context_text,
                              format_run_line, load_run_events, load_run_history,
                              model_for_run, pi_cloud_models, cloud_model_text,
                              run_metric_detail, run_timing_detail, snapshot_record,
                              run_source_label, write_history, _parse_time)
    from llmtop_sources import (CPU_POWER_DISPLAY_SCALE_W, GPU_POWER_DISPLAY_SCALE_W,
                              bar, collect_gpus,
                              collect_ollama, cpu_count, cpu_name, cpu_percent,
                              cpu_temperature, collect_cpu_power, get_ram_pct,
                              model_lines, read_cpu_totals)
    from llmtop_tui import current_display_runs
    lines = []
    st = collect_ollama(host)
    active_runs = current_display_runs(load_run_events())
    run = active_runs[0] if active_runs else None
    runs = load_run_history(limit=10)
    backfill_context_limits(runs, st.get("models", []))
    lines.append(f"{PIXEL_ICON[0]} llmtop {VERSION}  Ollama {st['version'] if st['ok'] else 'nicht erreichbar'}  {host}")
    token, _collector_url = collector_config()
    lines.append("Collector: " + ("konfiguriert" if token else "nicht konfiguriert"))
    if st["error"]:
        lines.append(f"Fehler: {st['error']}")
    gpus, gerr = collect_gpus(use_nvidia)
    prev = read_cpu_totals()
    cpu_power = collect_cpu_power(gpus=gpus)
    import time
    time.sleep(cpu_measure)
    cpu = cpu_percent(prev, read_cpu_totals())
    gpus, gerr = collect_gpus(use_nvidia)
    cpu_power = collect_cpu_power(gpus=gpus)
    lines.append(f"CPU {bar(cpu, 20)} {cpu:.1f}%" if cpu is not None else "CPU (Messung)")
    power_watt = cpu_power.get("watt")
    power_limit = cpu_power.get("limit")
    power_source = cpu_power.get("source", "keine CPU-Powerquelle")
    if power_watt is not None and power_limit and power_limit > 0:
        power_pct = min(100.0, 100.0 * power_watt / power_limit)
        lines.append(f"Power {bar(power_pct, 20)} {power_pct:.1f}%  "
                     f"{power_watt:.1f} W / {power_limit:.1f} W ({power_source})")
    elif power_watt is not None:
        display_pct = min(100.0, 100.0 * power_watt / CPU_POWER_DISPLAY_SCALE_W)
        lines.append(f"Power {bar(display_pct, 20)} {power_watt:.1f} W  ({power_source}; keine Grenze)")
    else:
        lines.append(f"Power {bar(None, 20)} n/a  ({power_source})")
    lines.append(f"CPU {cpu_name()}  ·  Kerne {cpu_count()}")
    cpu_temp, cpu_temp_source = cpu_temperature()
    if cpu_temp is not None:
        lines.append(f"CPU Temp {cpu_temp:.1f} °C ({cpu_temp_source})")
    ram_data = get_ram_pct()
    if ram_data and ram_data[0] is not None:
        ram_pct, ram_total_gib, ram_avail_gib = ram_data
        lines.append(f"RAM  {bar(ram_pct, 24)} {ram_pct:.1f}%  {ram_avail_gib:.1f} / {ram_total_gib:.1f} GiB frei")
    if gerr:
        lines.append(f"GPU {gerr}")
    for i, g in enumerate(gpus):
        if i:
            lines.append("  ─────────────── weitere GPU ───────────────")
        util = g["util"]
        util_text = f"{util:3d}%" if util is not None else "schläft" if g.get("asleep") else " n/a"
        lines.append(f"GPU{i} {g['name']} {bar(util, 20)} {util_text} ({g['source']})")
        if g.get("temp_c") is not None:
            lines.append(f"  Temp {g['temp_c']:.1f} °C ({g.get('temp_source') or g['source']})")
        if g["mem_total"] is not None and g["mem_used"] is not None:
            vram_pct = g["vram_pct"]
            pct_text = f"{vram_pct:.1f}%" if vram_pct is not None else "n/a"
            lines.append(f"  VRAM {bar(vram_pct, 12)} {pct_text}  {g['mem_used']:.0f} / {g['mem_total']:.0f} MiB")
        # Die interne GPU1/AMD-APU liefert denselben CPU-Powerwert; bei
        # vorhandener CPU-Power wird die doppelte GPU1-Zeile unterdrückt.
        if (g.get("power_scope") == "cpu" and power_watt is not None):
            continue
        if g["power_watt"] is not None or g.get("power_scope") == "cpu":
            if g["power_watt"] is None:
                lines.append("  Power [            ] n/a (keine GPU-Powerquelle)")
            else:
                limit = g.get("power_limit")
                if limit and limit > 0:
                    power_pct = min(100.0, 100.0 * g["power_watt"] / limit)
                    lines.append(f"  Power {bar(power_pct, 12)} {power_pct:.1f}%  {g['power_watt']:.1f} W / {limit:.0f} W")
                else:
                    power_pct = min(100.0, 100.0 * g["power_watt"] / GPU_POWER_DISPLAY_SCALE_W)
                    lines.append(f"  Power {bar(power_pct, 12)} {g['power_watt']:.1f} W (keine Grenze)")
    from llmtop_strata import collect_strata
    loaded = (list(st["models"]) if st["ok"] and not st["error"] else []) + collect_strata()["models"]
    for m in loaded:
        lines.extend(model_lines(m))
    if not loaded and st["ok"] and not st["error"]:
        lines.append("Kein Modell geladen (/api/ps ist leer)")
    for entry in pi_cloud_models(active_runs, st.get("models", [])):
        lines.append(cloud_model_text(entry))
    history_ok = write_history(snapshot_record(
        host, st, cpu, ram_data or (None, None, None), gpus, gerr, run, cpu_power))
    if active_runs:
        for item in active_runs:
            detail = run_metric_detail(item)
            lines.append(f"Aktueller Run {run_source_label(item)}  {item.get('model', '?')}  "
                         f"{item.get('status', 'unknown')}  {detail} · {run_timing_detail(item)} · "
                         f"{context_text(item, model_for_run(item, st.get('models', [])))}")
    else:
        lines.append("Aktuelle Runs: keine instrumentierten Requests")
    lines.append(f"History-Snapshots {'aktiv' if history_ok else 'nicht verfügbar'}")
    for item in runs:
        finished = _parse_time(item.get("finished_at"))
        local = finished.astimezone() if finished else None  # Ortszeit wie TUI und Weboberfläche
        when = ("?" if local is None else local.strftime("%H:%M")
                if local.date() == datetime.now().date() else local.strftime("%d.%m. %H:%M"))
        lines.append(format_run_line(item, f"Run-History {when}  {run_source_label(item)}  "
                                     f"{item['model']}  {item['status']}  ",
                                     model_for_run(item, st.get("models", []))))
    return lines


def open_bench_from_tui(host, use_nvidia):
    """Öffnet die Benchmark-Ansicht aus der Haupt-TUI; Fehler führen zurück zur TUI."""
    import llmtop_bench
    log = logging.getLogger(__name__)
    try:
        return llmtop_bench.run_tui(host, {"quit_label": "zurück"}, use_nvidia=use_nvidia,
                                    version=VERSION)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, urllib.error.URLError) as exc:
        log.warning("Benchmark-Ansicht fehlgeschlagen: %s", exc, exc_info=True)
        return 1


def run_web(host, bind, port, use_nvidia, rapl_sudo=False, allow_hosts=(), open_browser=False):
    """Startet die lokale Weboberfläche samt lokalem Collector (falls möglich)."""
    import llmtop_web
    from llmtop_adapters import ensure_local_collector
    collector = rapl_reader = None
    try:
        try:
            collector = ensure_local_collector()
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("Collector nicht gestartet: %s", exc)
        if rapl_sudo:
            from llmtop_sources import PrivilegedRaplReader
            rapl_reader = PrivilegedRaplReader.start(os.path.abspath(__file__))
        status = collector.status() if collector else None
        return llmtop_web.serve(host, VERSION, bind, port, use_nvidia=use_nvidia,
                                rapl_reader=rapl_reader, collector_status=status,
                                allow_hosts=allow_hosts, open_browser=open_browser)
    except (OSError, PermissionError, ValueError) as exc:
        sys.stderr.write(f"Weboberfläche fehlgeschlagen: {type(exc).__name__}: {exc}\n")
        return 2
    finally:
        if rapl_reader is not None:
            rapl_reader.stop()
        if collector is not None:
            collector.stop()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="llmtop", description="LLM Terminal Monitor für Ollama")
    ap.add_argument("--version", action="version", version=f"llmtop {VERSION}")
    ap.add_argument("--host", default=None)
    ap.add_argument("--interval", type=float, default=0.5, help="Refresh-Sekunden (TUI, 0.2-60)")
    request_group = ap.add_mutually_exclusive_group()
    request_group.add_argument("--chat", metavar="JSON", help="direkter /api/chat-Request mit Run-Metriken")
    request_group.add_argument("--generate", metavar="JSON", help="direkter /api/generate-Request mit Run-Metriken")
    request_group.add_argument("--collector", action="store_true", help="lokalen Run-Metrik-Collector starten")
    request_group.add_argument("--emit", metavar="DATEI", help="Schema-2-Testevent an Collector senden ('-' für stdin)")
    request_group.add_argument("--install-open-webui-adapter", action="store_true", help="Open-WebUI-Adapter per API installieren und aktivieren")
    request_group.add_argument("--install-hermes-adapter", action="store_true", help="native Hermes-Observer validieren und installieren")
    request_group.add_argument("--bench", action="store_true", help="Benchmark für lokale Ollama-Modelle ausführen")
    request_group.add_argument("--bench-list", action="store_true", help="gespeicherte Benchmark-Sitzungen auflisten")
    request_group.add_argument("--bench-show", metavar="ID", help="Ergebnisbericht einer Sitzung ('last' oder ID-Präfix)")
    request_group.add_argument("--bench-export", metavar="ID",
                               help="Ergebnisse einer Sitzung ('last' oder ID-Präfix) als CSV oder JSON ausgeben")
    request_group.add_argument("--bench-rejudge", metavar="ID", help="gespeicherte Antworten einer Sitzung nachträglich mit --bench-judge bewerten")
    request_group.add_argument("--bench-judges", action="store_true", help="verfügbare Judge-Quellen anzeigen (Ollama-Modelle und Agent-CLIs wie Codex)")
    request_group.add_argument("--web", action="store_true", help="lokale Weboberfläche mit Monitor, Runs, Benchmark und Ollama-Verwaltung starten")
    ap.add_argument("--bench-format", choices=("csv", "json"), metavar="{csv,json}",
                    help="Format für --bench-export: json (vollständige Sitzung, Standard) oder csv (je Modell)")
    ap.add_argument("--bench-detail", action="store_true",
                    help="mit --bench-export --bench-format csv: eine Zeile je Aufgabe statt je Modell")
    ap.add_argument("--bench-answers", action="store_true",
                    help="mit --bench-export --bench-format csv: gespeicherte (gekürzte) Antworten als Spalte je Aufgabe; "
                         "JSON enthält sie immer")
    ap.add_argument("--bench-out", metavar="DATEI", help="Ausgabedatei für --bench-export (Standard: stdout)")
    ap.add_argument("--bench-judge", metavar="QUELLE",
                    help="Judge für offene Aufgaben (getrennt von der Qualität): Ollama-Modell oder lokal "
                         "installiertes Agent-CLI, z. B. codex oder codex:MODELL (extern, siehe --bench-judges)")
    ap.add_argument("--bench-backend", choices=("ollama", "strata"), metavar="{ollama,strata}",
                    help="Backend für --bench: ollama (Standard) oder strata (OpenAI-kompatibel, "
                         "Key in LLMTOP_STRATA_KEY oder .env)")
    ap.add_argument("--strata-url", metavar="URL",
                    help="Strata-Adresse für --bench-backend strata; Standard http://127.0.0.1:8080")
    ap.add_argument("--bench-models", metavar="A,B", help="Modelle für --bench (kommagetrennt oder 'all')")
    ap.add_argument("--bench-categories", metavar="X,Y", help="Kategorien einschränken; Standard alle")
    ap.add_argument("--bench-profile", choices=("quick", "full", "hard"),
                    help="Aufgabenumfang: quick (9 Aufgaben), full (19) oder hard (alle 30, bis zu den schwersten); Standard quick")
    ap.add_argument("--bench-repeat", type=int, metavar="N", help="Wiederholungen je Aufgabe (1-10); Standard 1")
    ap.add_argument("--bench-no-exec", action="store_true", help="Code-Aufgaben nicht ausführen, nur Syntax prüfen")
    ap.add_argument("--bench-cooldown", type=float, metavar="S", help="Pause in Sekunden zwischen Modellen")
    ap.add_argument("--bench-think", choices=("an", "aus", "auto"), metavar="{an,aus,auto}",
                    help="Denkmodus der Modelle: an, aus oder auto = Modellstandard (Default)")
    ap.add_argument("--bench-num-predict", type=int, metavar="N",
                    help="Ausgabelimit in Tokens für alle Aufgaben (1-131072); Standard je Aufgabe")
    ap.add_argument("--bench-preset", metavar="NAME",
                    help="Vorbelegung für --bench: standard, ohne-denken, mit-denken, belastbar, "
                         "streuung, schwer, schnelltest; ausdrückliche --bench-*-Optionen haben Vorrang")
    ap.add_argument("--web-open", action="store_true",
                    help="mit --web: die Weboberfläche im Standardbrowser öffnen (läuft sie schon, nur öffnen)")
    ap.add_argument("--web-bind", metavar="ADRESSE", help="Bind-Adresse der Weboberfläche (Default 127.0.0.1)")
    ap.add_argument("--web-port", type=int, metavar="PORT", help="Port der Weboberfläche (Default 11436)")
    ap.add_argument("--web-allow-host", action="append", metavar="NAME", default=None,
                    help="zusätzlich erlaubter Host-Name der Weboberfläche, z. B. für einen DNS-Namen im LAN (mehrfach möglich)")
    request_group.add_argument("--strata-gateway", action="store_true",
                    help="OpenAI-kompatibles Gateway für Open WebUI: bietet alle Strata-Presets als Modelle an, "
                         "startet das passende bei Bedarf und hat einen festen Key (siehe README, Strata-Anbindung)")
    ap.add_argument("--gateway-bind", metavar="ADRESSE", help="Bind-Adresse des Gateways (Default 127.0.0.1 plus Docker-Gateway von Open WebUI)")
    ap.add_argument("--gateway-port", type=int, metavar="PORT", help="Port des Gateways (Default 11437)")
    ap.add_argument("--collector-bind", help="Collector-Bind-Adresse (Default 127.0.0.1)")
    ap.add_argument("--collector-port", type=int, help="Collector-Port (Default 11435)")
    ap.add_argument("--once", action="store_true", help="ein Einzel-Snapshot, kein Vollbild")
    ap.add_argument("--debug", action="store_true", help="detaillierte Diagnosemeldungen aktivieren")
    ap.add_argument("--log-file", metavar="DATEI", help="Diagnosemeldungen in diese Datei schreiben")
    ap.add_argument("--energy-rapl-sudo", action="store_true",
                    help="CPU-RAPL für direkte Runs über vorhandene sudo-Anmeldung lesen")
    ap.add_argument("--no-nvidia", action="store_true", help="nvidia-smi nicht verwenden")
    ap.add_argument("--rapl-helper", action="store_true", help=argparse.SUPPRESS)
    setup_group = ap.add_mutually_exclusive_group()
    setup_group.add_argument("--setup", action="store_true", help="Onboarding starten oder aktualisieren")
    setup_group.add_argument("--discover", action="store_true", help="lokale, Docker- und LAN-Instanzen anzeigen")
    setup_group.add_argument("--reset-setup", action="store_true", help="gespeicherte Onboarding-Konfiguration entfernen")
    args = ap.parse_args(argv)
    if args.energy_rapl_sudo and not (args.chat or args.generate or args.bench or args.web):
        ap.error("--energy-rapl-sudo ist nur mit --chat, --generate, --bench oder --web möglich")
    if (args.web_bind is not None or args.web_port is not None or args.web_allow_host or args.web_open) and not args.web:
        ap.error("--web-bind, --web-port, --web-allow-host und --web-open sind nur mit --web möglich")
    if (args.gateway_bind is not None or args.gateway_port is not None) and not args.strata_gateway:
        ap.error("--gateway-bind und --gateway-port sind nur mit --strata-gateway möglich")
    if args.gateway_port is not None and not 1 <= args.gateway_port <= 65535:
        ap.error("--gateway-port muss zwischen 1 und 65535 liegen")
    if args.web_port is not None and not 0 <= args.web_port <= 65535:
        ap.error("--web-port muss zwischen 0 und 65535 liegen")
    bench_options = (args.bench_models, args.bench_categories, args.bench_profile, args.bench_repeat,
                     args.bench_no_exec or None, args.bench_cooldown, args.bench_think,
                     args.bench_num_predict, args.bench_preset, args.bench_backend, args.strata_url)
    if (args.bench_format or args.bench_detail or args.bench_answers or args.bench_out) and not args.bench_export:
        ap.error("--bench-format, --bench-detail, --bench-answers und --bench-out sind nur mit --bench-export möglich")
    if (args.bench_detail or args.bench_answers) and (args.bench_format or "json") != "csv":
        ap.error("--bench-detail und --bench-answers gelten nur mit --bench-format csv")
    if args.bench_judge is not None and not (args.bench or args.bench_rejudge):
        ap.error("--bench-judge ist nur mit --bench oder --bench-rejudge möglich")
    if any(option is not None for option in bench_options) and not args.bench:
        ap.error("--bench-models, --bench-categories, --bench-profile, --bench-repeat, "
                 "--bench-no-exec, --bench-cooldown, --bench-think, --bench-num-predict, "
                 "--bench-preset, --bench-backend und --strata-url sind nur mit --bench möglich")
    if args.bench_preset is not None:
        import llmtop_bench
        if args.bench_preset not in llmtop_bench.PRESETS:
            ap.error(f"--bench-preset: unbekanntes Preset {args.bench_preset!r} "
                     f"(verfügbar: {', '.join(llmtop_bench.PRESETS)})")
    if args.strata_url is not None and args.bench_backend != "strata":
        ap.error("--strata-url ist nur mit --bench-backend strata möglich")
    if args.bench_num_predict is not None and not 1 <= args.bench_num_predict <= 131072:
        ap.error("--bench-num-predict muss zwischen 1 und 131072 liegen")
    if args.bench_repeat is not None and not 1 <= args.bench_repeat <= 10:
        ap.error("--bench-repeat muss zwischen 1 und 10 liegen")
    if not math.isfinite(args.interval):
        ap.error("--interval muss eine endliche Zahl sein")
    if args.bench_cooldown is not None and not 0 <= args.bench_cooldown <= 3600:
        ap.error("--bench-cooldown muss zwischen 0 und 3600 Sekunden liegen")
    is_tui = not (args.install_open_webui_adapter or args.install_hermes_adapter or args.collector or args.emit
                  or args.chat or args.generate or args.once or args.rapl_helper
                  or args.bench or args.bench_list or args.bench_show or args.bench_export or args.bench_rejudge
                  or args.bench_judges or args.web or args.strata_gateway
                  or args.setup or args.discover or args.reset_setup)
    bench_interactive = bool(args.bench and not args.once and sys.stdin.isatty() and sys.stdout.isatty())
    is_tui = is_tui or bench_interactive
    try:
        configure_logging(args.debug, args.log_file, tui=is_tui)
    except OSError as exc:
        sys.stderr.write(f"Logging konnte nicht eingerichtet werden: {type(exc).__name__}: {exc}\n")
        return 2
    logging.getLogger(__name__).debug("Start: once=%s, tui=%s", args.once, is_tui)
    if args.rapl_helper:
        from llmtop_sources import run_rapl_helper
        return run_rapl_helper()
    from llmtop_sources import normalize_ollama_host
    from llmtop_adapters import (ensure_local_collector, ensure_open_webui_adapter,
                                 ensure_pi_adapter, install_hermes_adapter,
                                 install_open_webui_adapter, print_discovery,
                                 run_onboarding)
    from llmtop_metrics import (configured_ollama_host, emit_run_event,
                                load_onboarding_config, onboarding_needed,
                                read_request_payload, reset_onboarding_config,
                                run_collector, run_ollama_request)
    host = normalize_ollama_host(args.host or os.environ.get("OLLAMA_HOST") or
                         configured_ollama_host() or DEFAULT_HOST)
    if args.discover:
        print_discovery()
        return 0
    if args.reset_setup:
        if sys.stdin.isatty() and input("Onboarding-Konfiguration wirklich löschen? [j/N] ").strip().lower() == "j":
            print("Onboarding-Konfiguration gelöscht." if reset_onboarding_config()
                  else "Keine Onboarding-Konfiguration vorhanden.")
            return 0
        print("Nicht gelöscht.")
        return 1
    if args.setup:
        if not sys.stdin.isatty():
            sys.stderr.write("--setup benötigt ein interaktives Terminal\n")
            return 1
        try:
            setup = run_onboarding(force=True)
            local_collector = ensure_local_collector()
            pi_active = ensure_pi_adapter()
            webui_action = ensure_open_webui_adapter()
            if setup.get("ollama_url") and not args.host and not os.environ.get("OLLAMA_HOST"):
                host = normalize_ollama_host(setup["ollama_url"])
            print(f"Pi-Adapter: {'aktiv' if pi_active else 'nicht aktiv'}")
            print(f"Open-WebUI-Adapter: {webui_action or 'nicht eingerichtet'}")
            return 0
        except (OSError, ValueError, urllib.error.URLError) as exc:
            sys.stderr.write(f"Onboarding fehlgeschlagen: {type(exc).__name__}: {exc}\n")
            return 2
        finally:
            if 'local_collector' in locals() and local_collector:
                local_collector.stop()
    if args.install_open_webui_adapter:
        try:
            action, function_id = install_open_webui_adapter()
            print(f"Open-WebUI-Adapter {function_id} {action} und global aktiviert")
            return 0
        except (OSError, ValueError, urllib.error.URLError) as exc:
            sys.stderr.write(f"Open-WebUI-Adapter fehlgeschlagen: {type(exc).__name__}: {exc}\n")
            return 2
    if args.install_hermes_adapter:
        try:
            target = install_hermes_adapter()
            print(f"Hermes-Adapter validiert und installiert: {target}")
            print("Hinweis: einen laufenden Hermes-Gateway-Prozess anschließend einmal neu starten.")
            return 0
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            sys.stderr.write(f"Hermes-Adapter fehlgeschlagen: {type(exc).__name__}: {exc}\n")
            return 2
    if args.collector:
        try:
            run_collector(args.collector_bind, args.collector_port)
            return 0
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"Collector fehlgeschlagen: {type(exc).__name__}: {exc}\n")
            return 2
    if args.emit:
        try:
            return 0 if emit_run_event(args.emit) else 2
        except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"Event konnte nicht gesendet werden: {type(exc).__name__}: {exc}\n")
            return 2
    if args.chat or args.generate:
        rapl_reader = None
        try:
            payload = read_request_payload(args.chat or args.generate)
            if args.energy_rapl_sudo:
                from llmtop_sources import PrivilegedRaplReader
                rapl_reader = PrivilegedRaplReader.start(os.path.abspath(__file__))
            run_ollama_request(host, "/api/chat" if args.chat else "/api/generate", payload,
                               use_nvidia=not args.no_nvidia, rapl_reader=rapl_reader)
            return 0
        except KeyboardInterrupt:
            sys.stderr.write("\nOllama-Run abgebrochen\n")
            return 130
        except (OSError, PermissionError, ValueError, urllib.error.URLError) as exc:
            sys.stderr.write(f"Ollama-Run fehlgeschlagen: {type(exc).__name__}: {exc}\n")
            return 2
    if args.strata_gateway:
        import llmtop_strata
        return llmtop_strata.serve_gateway(args.gateway_bind, args.gateway_port)
    if args.web:
        return run_web(host, args.web_bind, args.web_port, not args.no_nvidia, args.energy_rapl_sudo,
                       args.web_allow_host or (), args.web_open)
    if (args.bench_list or args.bench_show or args.bench_export or args.bench or args.bench_rejudge
            or args.bench_judges):
        import llmtop_bench
        if args.bench_judges:
            return llmtop_bench.cli_judges(host)
        if args.bench_list:
            return llmtop_bench.cli_list()
        if args.bench_show:
            return llmtop_bench.cli_show(args.bench_show)
        if args.bench_export:
            return llmtop_bench.cli_export(args.bench_export, args.bench_format or "json",
                                           args.bench_detail, args.bench_out, answers=args.bench_answers)
        if args.bench_rejudge:
            return llmtop_bench.cli_rejudge(host, args.bench_rejudge, args.bench_judge)
        categories = ([c.strip() for c in args.bench_categories.split(",") if c.strip()]
                      if args.bench_categories else None)
        bench_settings = {}
        if args.bench_think is not None:
            bench_settings["think"] = args.bench_think
        if args.bench_num_predict is not None:
            bench_settings["num_predict"] = args.bench_num_predict
        plan = llmtop_bench.apply_preset(
            args.bench_preset, args.bench_profile, args.bench_repeat, args.bench_cooldown,
            categories, bench_settings)
        rapl_reader = None
        try:
            if args.energy_rapl_sudo:
                from llmtop_sources import PrivilegedRaplReader
                rapl_reader = PrivilegedRaplReader.start(os.path.abspath(__file__))
            if bench_interactive:
                preset = {"models": args.bench_models, "categories": plan["categories"],
                          "profile": plan["profile"], "repeat": plan["repeat"],
                          "execute": not args.bench_no_exec, "cooldown": plan["cooldown"],
                          "judge": args.bench_judge, "settings": plan["settings"]}
                engine = (llmtop_bench.make_backend("strata", args.strata_url)
                          if args.bench_backend == "strata" else None)
                return llmtop_bench.run_tui(host, preset, use_nvidia=not args.no_nvidia,
                                            rapl_reader=rapl_reader, version=VERSION, backend=engine)
            return llmtop_bench.cli_run(
                host, args.bench_models, plan["categories"], plan["profile"],
                plan["repeat"], not args.bench_no_exec, plan["cooldown"],
                use_nvidia=not args.no_nvidia, rapl_reader=rapl_reader,
                judge=args.bench_judge, settings=plan["settings"],
                backend=args.bench_backend or "ollama", strata_url=args.strata_url)
        except (OSError, PermissionError) as exc:
            sys.stderr.write(f"Benchmark fehlgeschlagen: {type(exc).__name__}: {exc}\n")
            return 1
        finally:
            if rapl_reader is not None:
                rapl_reader.stop()
    if args.once:
        print("\n".join(snapshot_lines(host, not args.no_nvidia)))
        return 0
    if not sys.stdout.isatty():
        sys.stderr.write("kein Terminal gefunden; bitte --once verwenden\n")
        return 1
    # Im TUI-Betrieb werden Discovery, Onboarding, Collector und Adapter
    # unabhängig voneinander aufgebaut. Nach einem per Taste o gestarteten
    # Onboarding wird die TUI mit der neuen Konfiguration erneut aufgebaut.
    setup = run_onboarding() if onboarding_needed() else load_onboarding_config()
    from threading import Thread
    from llmtop_tui import _run_tui
    # Taste b wechselt in die Benchmark-Ansicht; danach kehrt die TUI mit
    # demselben, weiterlaufenden Collector zurück.
    refresh_services = True
    while True:
        if setup.get("ollama_url") and not args.host and not os.environ.get("OLLAMA_HOST"):
            host = normalize_ollama_host(setup["ollama_url"])
        if refresh_services:
            local_collector = ensure_local_collector()
            pi_adapter_active = ensure_pi_adapter()
            Thread(target=ensure_open_webui_adapter, name="llmtop-open-webui", daemon=True).start()
        result = _run_tui(host, min(60.0, max(0.2, args.interval)), not args.no_nvidia, VERSION,
                          PIXEL_ICON, pi_adapter_active, collector=local_collector)
        if result == "bench":
            open_bench_from_tui(host, not args.no_nvidia)
            refresh_services = False
            continue
        refresh_services = True
        if result != "onboarding":
            return result
        try:
            setup = run_onboarding(force=True)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            sys.stderr.write(f"Onboarding fehlgeschlagen: {type(exc).__name__}: {exc}\n")
            return 2


if __name__ == "__main__":
    sys.exit(main())
