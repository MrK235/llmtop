"""curses-Oberflaeche fuer llmtop."""
import curses
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import datetime, timezone

VERSION = "?"
PIXEL_ICON = ("╔══════╗", "║ >▞_  ║", "║  LLM ║", "╚══════╝")
HISTORY_WRITE_INTERVAL = 60.0  # Sekunden; je Eintrag wird eine Zeile angehängt
# Fußzeile: (Taste, Bezeichnung, Priorität). Bei wenig Platz entfallen zuerst die
# Einträge mit der höchsten Prioritätszahl; q und h bleiben immer sichtbar.
FOOTER_ITEMS = (("q", "Ende", 0), ("h", "Hilfe", 0), ("b", "Bench", 1), ("r", "Neustart", 4),
                ("o", "Setup", 5), ("x", "sudo", 5), ("c", "löschen", 4), ("↵", "Details", 1),
                ("↑↓", "Cursor", 1), ("a", "Fokus", 2), ("s ▴▾", "Sortierung", 2))
FOOTER_SEPARATOR = "   "


def fit_footer(items, width, separator=FOOTER_SEPARATOR):
    """Wählt Fußzeilen-Einträge nach Priorität, behält aber ihre Reihenfolge bei."""
    chosen = list(items)
    text = lambda entries: separator.join(f"{key} {label}" for key, label, _prio in entries)
    while chosen and len(text(chosen)) > width:
        worst = max(prio for _key, _label, prio in chosen)
        if worst == 0:
            break
        index = max(i for i, item in enumerate(chosen) if item[2] == worst)
        del chosen[index]
    return text(chosen)


FOOTER_TEXT = fit_footer(FOOTER_ITEMS, 10 ** 6)

from llmtop_metrics import (
    DEFAULT_RUN_HISTORY_LIMIT, HISTORY_COLUMNS, CollectorService, _parse_time, _token_value,
    backfill_context_limits, clear_run_history, compact_tokens, context_values, run_history_path,
    format_duration, history_header_label, pi_cloud_models, load_run_events, load_run_history, model_for_run,
    prefill_cell, run_group_key, run_identity_label, run_timing_detail, snapshot_record,
    sort_run_history, run_source_label, source_label, token_rate, total_tokens, ttft_cell,
    write_history,
)
log = logging.getLogger(__name__)

from llmtop_adapters import hermes_adapter_status
from llmtop_strata import collect_strata
from llmtop_sources import (
    CPU_POWER_DISPLAY_SCALE_W, GPU_POWER_DISPLAY_SCALE_W, PrivilegedRaplReader,
    bar, collect_cpu_power, is_uma_gpu, primary_gpu,
    collect_gpus, collect_ollama, cpu_count, cpu_name, cpu_percent,
    cpu_temperature, get_ram_pct, read_cpu_totals, unload_text,
)
def _add(scr, y, x, text, attr=0, indent=True):
    """Zeichnet normalen Inhalt mit einem linken Leerzeichen-Rand."""
    h, w = scr.getmaxyx()
    if indent:
        x += 1
    if y < 0 or y >= h or x >= w:
        return
    s = cut_width(text, w - x - 1)
    if not s:
        return
    try:
        scr.addstr(y, x, s, attr)
    except curses.error:
        pass


def text_width(text):
    """Breite in Terminalspalten: ostasiatische Zeichen und Emojis belegen zwei, Akzente keine."""
    if text.isascii():
        return len(text)
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in text)


def cut_width(text, width):
    """Längster Anfang von `text`, der in `width` Spalten passt."""
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    used = 0
    for index, char in enumerate(text):
        used += text_width(char)
        if used > width:
            return text[:index]
    return text


def pad_width(text, width):
    """Schneidet auf `width` Spalten zu und füllt mit Leerzeichen auf."""
    text = cut_width(text, width)
    return text + " " * (width - text_width(text))


def _fit(text, width):
    """Kürzt sichtbar mit „…“, statt Werte stillschweigend abzuschneiden."""
    text = str(text)
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    return cut_width(text, width - 1) + "…" if width > 1 else cut_width(text, width)


def _context_text(pct, width):
    """Kontextzelle passend zur Spaltenbreite; der Prozentwert bleibt immer sichtbar."""
    pct_text = (f"{pct:.0f}%" if pct is not None else "n/a").rjust(4)  # Klammern bleiben untereinander
    bar_w = min(12, width - len(pct_text) - 3)
    return f"{bar(pct, bar_w)} {pct_text}" if bar_w >= 3 else pct_text.strip()


def _local_time(value):
    parsed = _parse_time(value)
    return parsed.astimezone() if parsed else None


def _time_text(value, wide):
    """Zeitspalte in Ortszeit: breit mit Datum, schmal heute HH:MM, sonst Tag.Monat."""
    stamp = _local_time(value)
    if not stamp:
        return "n/a"
    if wide:
        return stamp.strftime("%d.%m %H:%M")
    return stamp.strftime("%H:%M") if stamp.date() == datetime.now().astimezone().date() else stamp.strftime("%d.%m")


_GROUP_CACHE = {"key": None, "runs": None, "value": None}
_WIDTH_CACHE = {}


def grouped_history(runs, column="zeit", descending=True):
    """Sortierte Runs und Gruppen; zwischengespeichert, solange sich die Liste nicht ändert."""
    key = (id(runs), len(runs), column, descending)
    if _GROUP_CACHE["key"] == key and _GROUP_CACHE["runs"] is runs:
        return _GROUP_CACHE["value"]
    sorted_runs = sort_run_history(runs, column, descending)
    value = (sorted_runs, build_history_groups(sorted_runs, column, descending))
    _GROUP_CACHE.update(key=key, runs=runs, value=value)
    return value


def _cached_widths(key, compute):
    """Spaltenbreiten der History nur bei geänderten Daten, Größe oder Sortierung neu berechnen."""
    if key not in _WIDTH_CACHE:
        if len(_WIDTH_CACHE) > 16:
            _WIDTH_CACHE.clear()
        _WIDTH_CACHE[key] = compute()
    return _WIDTH_CACHE[key]


def _temp_color(colors, temp_c):
    if temp_c is None:
        return colors["secondary"]
    if temp_c >= 85:
        return colors["error"]
    if temp_c >= 70:
        return colors["status_yellow"]
    return colors["status_green"]


def _util_color(colors, pct):
    """Färbt Auslastungsbalken in vier abgestuften Statusfarben."""
    if pct is None:
        return colors["secondary"]
    if pct > 90:
        return colors["error"]
    if pct >= 60:
        return colors["status_orange"]
    if pct >= 30:
        return colors["status_amber"]
    return colors["status_green"]


def _offload_color(colors, gpu_pct):
    """Farbe des Modell-Offloads: GPU gut, ausgeglichen neutral, CPU-Fallback."""
    if gpu_pct is None:
        return colors["secondary"]
    if gpu_pct > 55:
        return colors["offload_good"]
    if gpu_pct >= 45:
        return colors["offload_mixed"]
    return colors["offload_cpu"]


RUN_STATUS_LABELS = {"running": "aktiv", "completed": "erledigt",
                     "cancelled": "abgebrochen", "error": "Fehler"}


def _rate_color(colors, rate):
    """Hebt langsame und sehr schnelle Ausgaberaten eindeutig hervor."""
    if rate is None or rate <= 0:
        return colors["secondary"]
    if rate < 10:
        return colors["rate_error"]
    if rate < 50:
        return colors["rate_yellow"]
    return colors["rate_green"]


def history_group_key(run):
    """Liefert den quellengetrennten, stabilen Schlüssel einer History-Gruppe."""
    return (run.get("source", "legacy"), run_group_key(run))


def _history_time(value):
    return _parse_time(value) or datetime.min.replace(tzinfo=datetime.now().astimezone().tzinfo)


def live_duration(run, now=None):
    """Liefert für aktive Runs sofort die verstrichene Zeit seit dem Start."""
    measured = _token_value(run, "total_duration_s")
    if run.get("status") in ("completed", "error", "cancelled"):
        return measured
    started = _parse_time(run.get("started_at"))
    if not started:
        return measured
    current = now or datetime.now(timezone.utc)
    elapsed = max(0.0, (current.astimezone(timezone.utc) - started).total_seconds())
    return max(measured or 0.0, elapsed)


def current_display_runs(runs):
    """Zeigt pro WebUI-Chat nur den neuesten, relevantesten Live-Run."""
    regular = []
    webui_groups = {}
    for run in runs or []:
        if run.get("source") != "open-webui":
            regular.append(run)
            continue
        webui_groups.setdefault(run_group_key(run), []).append(run)
    for group in webui_groups.values():
        active = [run for run in group if run.get("status") not in
                  ("completed", "error", "cancelled")]
        candidates = active or group
        regular.append(max(candidates, key=lambda run: (
            _parse_time(run.get("started_at") or run.get("finished_at") or
                        run.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc),
            str(run.get("run_id", "")))))
    return regular


def _latest_history_run(runs):
    """Wählt den neuesten Abschluss mit stabilen Zeit- und ID-Tie-Breakern."""
    return max(runs, key=lambda run: (_history_time(run.get("finished_at")),
                                      _history_time(run.get("updated_at")),
                                      _history_time(run.get("started_at")),
                                      str(run.get("run_id", ""))))


def energy_supported(run):
    """Quellen mit lokal gemessener Energie (Cloud-Runs haben keinen sinnvollen Wert)."""
    if not isinstance(run, dict):
        return False
    source = run.get("source")
    return (source in ("open-webui", "bench", "ollama-cli") or
            (source == "hermes" and run.get("execution_scope") == "local") or
            (source == "pi" and str(run.get("provider", "")).casefold() == "ollama"))


def _webui_energy_wh(run):
    """Liefert gemessene Energie lokaler Runs (WebUI, Benchmark, Client, Pi/Hermes lokal) in Wh."""
    if not energy_supported(run):
        return None
    energy = run.get("energy")
    value = energy.get("energy_j") if isinstance(energy, dict) else None
    return value / 3600.0 if isinstance(value, (int, float)) and value >= 0 else None


def _history_duration(run):
    """Liefert die Laufzeit eines Runs, ersatzweise aus Start und Ende."""
    duration = _token_value(run, "total_duration_s")
    if duration is not None:
        return duration
    started = _parse_time(run.get("started_at"))
    finished = _parse_time(run.get("finished_at"))
    if started and finished and finished >= started:
        return (finished - started).total_seconds()
    return None


def aggregate_history_group(group):
    """Erzeugt die Gruppenzeile aus neuesten Werten und Gruppensummen."""
    latest = _latest_history_run(group["runs"])
    aggregate = dict(latest)
    aggregate["run_id"] = f"group:{group['key']}"
    aggregate["model"] = f"{latest.get('model', '?')} ×{len(group['runs'])}"

    # Nur Werte desselben repräsentativen Runs dürfen normalisiert werden.
    if (aggregate.get("context_tokens") is None and
            _token_value(aggregate, "prompt_tokens") is not None and
            _token_value(aggregate, "output_tokens") is not None):
        aggregate["context_tokens"] = (aggregate["prompt_tokens"] +
                                        aggregate["output_tokens"])
    # Die Rate gehört zum repräsentativen Run: ohne eigene Generierungsdauer
    # wird dessen eigene Dauer festgehalten, bevor die Gruppendauer summiert wird.
    latest_rate = token_rate(latest)
    output_tokens = _token_value(latest, "output_tokens")
    if latest_rate and output_tokens and _token_value(aggregate, "eval_duration_s") is None:
        aggregate["eval_duration_s"] = output_tokens / latest_rate
    durations = [_history_duration(run) for run in group["runs"]]
    if durations and all(value is not None for value in durations):
        aggregate["total_duration_s"] = sum(durations)

    aggregate["compactions"] = sum(
        _token_value(run, "compactions") or 0 for run in group["runs"])

    energies = [_webui_energy_wh(run) for run in group["runs"]]
    measured_energies = [value for value in energies if value is not None]
    if measured_energies:
        aggregate["energy"] = {"energy_j": sum(measured_energies) * 3600.0,
                                 "energy_scope": "group-sum"}
    else:
        aggregate.pop("energy", None)
    source = run_source_label(aggregate)
    if aggregate.get("source") == "open-webui":
        source = source.replace("Open WebUI", "WebUI", 1)
    # Die Kennung stammt aus dem repräsentativen Run; die synthetische
    # Gruppen-run_id darf nie als Python-Tupel in der Anzeige landen.
    identity = run_identity_label(latest)
    aggregate["_source_label"] = f"{source} · {identity}"
    return aggregate


def _history_token_chart(values, compactions, models, run_labels=None, time_text=None,
                         width=None):
    """Erstellt ein gefülltes Token-Zeitdiagramm mit zentrierter Run-Achse."""
    present = [(index, value) for index, value in enumerate(values)
               if isinstance(value, (int, float))]
    if not present:
        return [("Tokens: keine Werte", False)]
    count = len(values)
    run_labels = run_labels or [str(index + 1) for index in range(count)]
    # Ein einzelner Run beansprucht höchstens vier Zeichen. Bei breitem
    # Terminal darf das Diagramm entsprechend mehr Runs gleichzeitig zeigen.
    default_width = min(72, max(8, count * 4))
    width = min(max(8, int(width)), max(8, count * 4)) if width is not None else default_width
    height = 8
    maximum = max(1.0, float(max(value for _index, value in present)))
    bars = []
    for index, value in present:
        x1 = round(index * width / count)
        x2 = max(x1 + 1, round((index + 1) * width / count))
        y = round((height - 1) * (1.0 - value / maximum))
        bars.append((x1, min(width, x2), y, index))
    grid = [[" " for _ in range(width)] for _ in range(height)]

    for x1, x2, y1, index in bars:
        for x in range(x1, x2):
            for y in range(y1, height):
                grid[y][x] = "░"
    def marker_row(predicate, marker):
        row = [" " for _ in range(width)]
        for x1, x2, _y, index in bars:
            if predicate(index):
                row[min(width - 1, x1 + (x2 - x1) // 2)] = marker
        return "".join(row)

    def compaction_marker(index):
        return index < len(compactions) and compactions[index] > 0

    def model_marker(index):
        return (index > 0 and index < len(models) and models[index] and
                index - 1 < len(models) and models[index - 1] and
                models[index] != models[index - 1])

    lines = []
    for row, cells in enumerate(grid):
        label_value = maximum * (height - 1 - row) / (height - 1)
        lines.append((f"{compact_tokens(label_value):>7} ┤" + "".join(cells), False))
    run_row = [" " for _ in range(width)]
    for x1, x2, _y, index in bars:
        label = run_labels[index] if index < len(run_labels) else str(index + 1)
        if len(label) <= x2 - x1:
            start = x1 + (x2 - x1 - len(label)) // 2
            run_row[start:start + len(label)] = label
    lines.append(("        └" + "─" * width, False))
    lines.append(("Run     " + "".join(run_row), False))
    lines.append(("Komp.   " + marker_row(compaction_marker, "C"), False))
    lines.append(("Modell  " + marker_row(model_marker, "M"), False))
    if time_text:
        lines.append((f"Zeit    {time_text}", False))
    return lines


def history_overlay_lines(overlay, chart_width=None):
    """Erstellt geordnete, scrollbare Detailzeilen für eine History-Gruppe."""
    group = overlay.get("group", {})
    aggregate = group.get("aggregate", {})
    runs = group.get("runs", [])
    chronological = list(reversed(runs))
    lines = [("Zusammenfassung", True)]
    source = aggregate.get("_source_label") or run_source_label(aggregate)
    lines.extend((text, False) for text in (
        f"Gruppe       {source}",
        f"Modell       {aggregate.get('model', '?')}",
        f"Läufe        {len(runs)}",
        f"Status       {RUN_STATUS_LABELS.get(aggregate.get('status'), aggregate.get('status', 'n/a'))}",
        f"Art          {aggregate.get('run_kind', 'n/a')}",
        f"Plattform    {aggregate.get('platform', 'n/a')}",
        f"Aktivität    {aggregate.get('activity', 'n/a')}" if aggregate.get('activity') else "Aktivität    n/a",
        f"Elternlauf   {str(aggregate.get('parent_session_id', 'n/a'))[:12]}",
        f"Dauer        {format_duration(_token_value(aggregate, 'total_duration_s'))}",
        f"Prefill      {prefill_cell(aggregate)}",
        f"TTFT         {ttft_cell(aggregate)}",
        f"Tokens       {compact_tokens(total_tokens(aggregate)) if total_tokens(aggregate) is not None else 'n/a'}"
        + (" · Agenten-Summe" if aggregate.get("source") == "hermes" else ""),
        f"Komp.        {_token_value(aggregate, 'compactions') or 0}",
        f"Verbrauch    {(_webui_energy_wh(aggregate) or 0):.3f} Wh"
        if _webui_energy_wh(aggregate) is not None else "Verbrauch    n/a",
    ))
    if len(chronological) > 1:
        lines.append(("Session-Verlauf Tokens", True))
        token_values = [(_token_value(run, "context_tokens")
                        if _token_value(run, "context_tokens") is not None
                        else total_tokens(run)) for run in chronological]
        compactions = [_token_value(run, "compactions") or 0 for run in chronological]
        first_time = _parse_time(chronological[0].get("finished_at"))
        last_time = _parse_time(chronological[-1].get("finished_at"))
        first_label = first_time.strftime("%d.%m %H:%M") if first_time else "n/a"
        last_label = last_time.strftime("%d.%m %H:%M") if last_time else "n/a"
        chart_runs = chronological
        chart_labels = [str(index + 1) for index in range(len(chart_runs))]
        max_chart_runs = max(24, chart_width // 3) if chart_width else 24
        if len(chronological) > max_chart_runs:
            # Bei langen Sessions werden die verfügbaren Diagrammspalten
            # gleichmäßig auf nummerierte Zeitabschnitte verteilt.
            chunk_size = (len(chronological) + max_chart_runs - 1) // max_chart_runs
            chart_runs = [chronological[start:start + chunk_size]
                          for start in range(0, len(chronological), chunk_size)]
            chart_labels = [str(start + 1) for start in range(
                0, len(chronological), chunk_size)]
            token_values = [next(((_token_value(run, "context_tokens")
                                   if _token_value(run, "context_tokens") is not None
                                   else total_tokens(run))
                                  for run in reversed(chunk)
                                  if (_token_value(run, "context_tokens") is not None
                                      or total_tokens(run) is not None)), None)
                            for chunk in chart_runs]
            compactions = [max((_token_value(run, "compactions") or 0 for run in chunk),
                               default=0) for chunk in chart_runs]
            models = [chunk[-1].get("model") for chunk in chart_runs]
        else:
            models = [run.get("model") for run in chart_runs]
        lines.extend(_history_token_chart(
            token_values, compactions, models, chart_labels,
            f"{first_label} → {last_label}", chart_width))
    for index, run in enumerate(runs, 1):
        lines.append((f"Lauf {index} · {run.get('run_id', 'n/a')}", True))
        lines.extend((f"  {text}", False) for text in _run_summary_lines(run))
        lines.append(("  Rohdaten", False))
        keys = [key for key in sorted(run) if not key.startswith("_") and key != "age_seconds"]
        key_width = max([18] + [len(key) for key in keys])
        for key in keys:
            value = run[key]
            if (run.get("source") == "hermes" and key in
                    {"session_id", "lineage_id", "parent_session_id", "source_run_id", "run_id"}):
                value = str(value)[:12]
            if isinstance(value, float):
                # Messwerte lesbar runden; ganze Zahlen bleiben unverändert.
                value = f"{value:.4g}" if abs(value) < 1000 else f"{value:.1f}"
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            lines.append((f"{key:<{key_width}} {value}", False))
    return lines


def _run_summary_lines(run):
    """Beschriftete Kernwerte eines Runs (Ortszeit, gerundet) für das Detailfenster."""
    def stamp(key):
        value = _local_time(run.get(key))
        return value.strftime("%d.%m.%Y %H:%M:%S") if value else None

    def seconds(key):
        value = _token_value(run, key)
        return f"{value:.2f} s" if value is not None else None

    def tokens(key):
        value = _token_value(run, key)
        return compact_tokens(value) if value is not None else None
    used, limit, pct = context_values(run, None)
    rate = token_rate(run)
    energy = _webui_energy_wh(run)
    rows = (("Quelle", run_source_label(run)), ("Modell", run.get("model")),
            ("Status", RUN_STATUS_LABELS.get(run.get("status"), run.get("status"))),
            ("Start", stamp("started_at")), ("Ende", stamp("finished_at")),
            ("Prompt", tokens("prompt_tokens")), ("Ausgabe", tokens("output_tokens")),
            ("Kontext", f"{compact_tokens(used)} / {compact_tokens(limit)} ({pct:.0f} %)"
             if used is not None and limit and pct is not None else tokens("context_tokens")),
            ("Tok/s", f"{rate:.1f}" if rate is not None else None),
            ("TTFT", seconds("first_token_duration_s")), ("Laden", seconds("load_duration_s")),
            ("Prefill", seconds("prompt_eval_duration_s")), ("Decode", seconds("eval_duration_s")),
            ("Dauer", format_duration(_history_duration(run)) if _history_duration(run) is not None else None),
            ("Energie", f"{energy:.3f} Wh" if energy is not None else None),
            ("Kompaktierungen", _token_value(run, "compactions") or None), ("Fehler", run.get("error")))
    return [f"{label:<16} {value}" for label, value in rows if value not in (None, "")]


def draw_history_overlay(scr, overlay, colors, offset=0):
    """Zeichnet ein scrollbares Detailfenster über der TUI."""
    h, w = scr.getmaxyx()
    # Breiter als das klassische Overlay, aber bewusst nicht fensterfüllend.
    chart_width = min(96, max(8, w - 16))
    lines = history_overlay_lines(overlay, chart_width)
    content_width = max((text_width(text) for text, _attr in lines), default=1)
    bw = max(1, min(w - 2, 112, max(50, content_width + 4)))
    visible = max(1, min(len(lines), h - 4))
    max_offset = max(0, len(lines) - visible)
    offset = max(0, min(offset, max_offset))
    bh = visible + 2
    x0 = max(0, (w - bw) // 2)
    y0 = max(0, (h - bh) // 2)
    runs = overlay.get("group", {}).get("runs", [])
    title = (" Session-Metadaten" if len(runs) > 1 else " Run-Details") + " · Esc schließt "
    inner = max(0, bw - 2)
    top = "╭" + title + "─" * max(0, inner - len(title)) + "╮"
    bottom = "╰" + "─" * inner + "╯"
    _add(scr, y0, x0, top[:bw], colors["structure"], indent=False)
    for row, (text, heading) in enumerate(lines[offset:offset + visible], 1):
        attr = colors["structure"] if heading else colors["secondary"]
        body = pad_width(text, max(0, inner - 2))
        _add(scr, y0 + row, x0, "│ " + body + " │", attr, indent=False)
    _add(scr, y0 + bh - 1, x0, bottom[:bw], colors["structure"], indent=False)
    return offset


def indented_history_run(run):
    """Rückt ausschließlich die Quelle eines untergeordneten History-Runs ein."""
    child = dict(run)
    # Die Gruppenzeile beginnt bereits mit dem zweistelligen Aufklappmarker.
    # Vier Leerzeichen setzen den eigentlichen Quelltext zwei Spalten dahinter.
    child["_source_label"] = "    " + run_source_label(run)
    # Das Zeitfeld wird innerhalb seiner eigenen Spalte um zwei Zeichen
    # eingerückt; die Spaltenberechnung berücksichtigt diese Breite.
    child["_history_child"] = True
    return child


def build_history_groups(sorted_runs, column="zeit", descending=True):
    """Baut Gruppen nach den sichtbaren Werten ihrer neuesten Runs."""
    groups = {}
    for run in sorted_runs:
        key = history_group_key(run)
        group = groups.setdefault(key, {"key": key, "runs": [], "first": run})
        group["runs"].append(run)
    result = []
    for group in groups.values():
        field, _value = group["key"][1]
        group["grouped"] = len(group["runs"]) > 1 or field != "run_id"
        group["aggregate"] = aggregate_history_group(group)
        result.append(group)
    # Die Kopfzeilen und ihre Sortierung verwenden dieselben repräsentativen
    # Werte. Die Reihenfolge der Einzelruns innerhalb einer Gruppe bleibt dabei
    # unverändert.
    aggregates = sort_run_history([group["aggregate"] for group in result], column, descending)
    by_id = {id(group["aggregate"]): group for group in result}
    return [by_id[id(aggregate)] for aggregate in aggregates]


def history_display_items(runs, column="zeit", descending=True, expanded=()):
    """Liefert den sichtbaren History-Strom aus Gruppen- und Run-Zeilen."""
    sorted_runs, groups = grouped_history(runs, column, descending)
    expanded = set(expanded or ())
    items = []
    for group in groups:
        group_key = group["key"]
        if group["grouped"]:
            items.append({"kind": "group", "key": ("group", group_key), "group": group})
            if group_key not in expanded:
                continue
        for run in group["runs"]:
            items.append({"kind": "run", "key": ("run", group_key, run.get("run_id")),
                          "group_key": group_key, "grouped": group["grouped"], "run": run})
    return sorted_runs, items


def normalize_history_state(state):
    """Korrigiert Cursor, aufgeklappte Gruppen und leere History-Zustände."""
    sorted_runs, items = history_display_items(
        state.get("run_history", []), state.get("history_sort", "zeit"),
        state.get("history_desc", True), state.get("history_expanded", ()))
    group_keys = {group["key"] for group in grouped_history(
        state.get("run_history", []), state.get("history_sort", "zeit"), state.get("history_desc", True))[1]
        if group["grouped"]}
    state["history_expanded"] = set(state.get("history_expanded", ())) & group_keys
    item_keys = [item["key"] for item in items]
    if state.get("history_cursor") not in item_keys:
        state["history_cursor"] = item_keys[0] if item_keys else None
    return sorted_runs, items


def _init_colors():
    """Zentrale Farbrollen: Struktur, Status, Offload und Sekundärtext."""
    c = {"structure": curses.A_BOLD, "secondary": curses.A_DIM,
         "group": curses.A_NORMAL, "cursor": curses.A_REVERSE,
         "model_name": curses.A_DIM | curses.A_UNDERLINE, "context_label": curses.A_BOLD,
         "bar_bracket": curses.A_NORMAL,
         "status_green": curses.A_BOLD, "status_yellow": curses.A_BOLD,
         "status_amber": curses.A_BOLD, "status_orange": curses.A_BOLD,
         "rate_green": 0, "rate_yellow": 0, "rate_error": 0,
         "error": curses.A_BOLD, "offload_good": curses.A_BOLD,
         "offload_mixed": curses.A_BOLD, "offload_cpu": curses.A_BOLD}
    if curses.COLORS >= 8:
        # Standardhintergrund des Terminals behalten (-1): kein schwarzer Block in
        # hellen oder transparenten Terminals. Ohne Unterstützung bleibt Schwarz.
        try:
            curses.use_default_colors()
            bg, fg = -1, -1
        except curses.error:
            bg, fg = curses.COLOR_BLACK, curses.COLOR_WHITE
        curses.init_pair(1, curses.COLOR_GREEN, bg)
        curses.init_pair(2, curses.COLOR_YELLOW, bg)
        curses.init_pair(3, curses.COLOR_RED, bg)
        curses.init_pair(4, curses.COLOR_CYAN, bg)
        curses.init_pair(5, curses.COLOR_MAGENTA, bg)
        curses.init_pair(6, fg, bg)
        curses.init_pair(7, curses.COLOR_BLACK, curses.COLOR_CYAN)
        c["status_green"] = curses.color_pair(1) | curses.A_BOLD
        c["bar_bracket"] = curses.color_pair(4)
        c["context_label"] = curses.color_pair(4) | curses.A_BOLD
        c["status_yellow"] = curses.color_pair(2) | curses.A_BOLD
        # 256-Farbterminals erhalten Orange und ein nur wenig helleres Amber.
        # Im 8-Farb-Fallback unterscheiden sich beide über die Fettdarstellung.
        c["status_amber"] = curses.color_pair(2) | curses.A_BOLD
        c["status_orange"] = curses.color_pair(2)
        if curses.COLORS >= 256:
            curses.init_pair(8, 214, bg)
            curses.init_pair(9, 208, bg)
            c["status_amber"] = curses.color_pair(8) | curses.A_BOLD
            c["status_orange"] = curses.color_pair(9) | curses.A_BOLD
        c["rate_green"] = curses.color_pair(1)
        c["rate_yellow"] = curses.color_pair(2)
        c["rate_error"] = curses.color_pair(3)
        c["error"] = curses.color_pair(3) | curses.A_BOLD
        c["structure"] = curses.color_pair(4) | curses.A_BOLD
        # Gedimmtes Weiß ergibt die gewünschte graue Gruppenzeile, ohne
        # terminalspezifische Fettdarstellung.
        c["group"] = curses.color_pair(6) | curses.A_DIM
        c["cursor"] = curses.color_pair(7)
        c["offload_good"] = curses.color_pair(1) | curses.A_BOLD
        c["offload_mixed"] = curses.color_pair(2) | curses.A_BOLD
        c["offload_cpu"] = curses.color_pair(3) | curses.A_BOLD
    return c


NARROW_COLUMNS = ("zeit", "quelle", "modell", "status")
MID_COLUMNS = NARROW_COLUMNS + ("tokens", "komp", "kontext", "rate", "dauer")
WIDE_COLUMNS = MID_COLUMNS + ("prefill", "ttft", "wh")
# Bei Platzmangel entfallen Spalten in dieser Reihenfolge; Zahlen werden nie gekürzt.
# Der Kontextbalken wiederholt nur das Verhältnis aus der Tokenspalte und entfällt vor Tok/s.
DROP_ORDER = ("wh", "ttft", "prefill", "komp", "kontext", "dauer", "rate", "tokens")
NUMERIC_COLUMNS = frozenset(("tokens", "komp", "rate", "dauer", "prefill", "ttft", "wh"))


def fit_columns(widths, names, available, header_width):
    """Verteilt die Breite: Quelle und Kontext zuerst kürzen, Modell erst danach,
    dann ganze Zahlenspalten weglassen; Zahlen selbst werden nie abgeschnitten."""
    names = list(names)
    natural, widths = dict(widths), dict(widths)

    def total():
        return sum(widths[n] for n in names) + len(names) - 1

    def shrink(name, target):
        if name in names and total() > available:
            floor = max(target, header_width(name))
            widths[name] = max(floor, min(widths[name], widths[name] - (total() - available)))

    shrink("quelle", 18)
    shrink("kontext", 11)   # kürzerer Balken, Prozentwert bleibt
    shrink("modell", 18)
    shrink("quelle", 12)    # Tok/s und Uhrzeit sind wichtiger als die volle Kennung
    shrink("modell", 16)
    for name in DROP_ORDER:
        if total() <= available:
            break
        if name in names:
            names.remove(name)
    shrink("quelle", 6)
    shrink("modell", 8)
    shrink("kontext", 5)
    shrink("status", 8)
    # Durch weggelassene Spalten frei gewordenen Platz zurückgeben.
    for name in ("modell", "quelle"):
        if name in names:
            widths[name] += max(0, min(natural[name] - widths[name], available - total()))
    return tuple((name, widths[name]) for name in names)


def _draw(scr, st, host, interval):
    scr.erase()
    h, w = scr.getmaxyx()
    if h < 18 or w < 40:
        _add(scr, 0, 0, "Terminal zu klein (min. 40x18)", st["colors"]["error"])
        scr.refresh()
        return
    colors = st["colors"]
    history_runs, history_items = normalize_history_state(st)
    displayed_runs = current_display_runs(st.get("runs", []))
    cursor_attr = colors["cursor"]
    label_w = 9
    bar_w = max(8, min(24, w - 50))
    oll = st["ollama"]
    wide_time = w >= 80  # Datum und Uhrzeit; darunter heute HH:MM, sonst Tag.Monat
    run_focus = bool(st.get("run_focus"))
    row_map = st["_row_map"] = {}

    def section(row, title, focused=False):
        prefix = "── "
        _add(scr, row, 0, f"{prefix}{title} " + "─" * max(0, w - len(prefix) - len(title) - 2),
             colors["structure"], indent=False)
        if focused:
            _add(scr, row, len(prefix), title, cursor_attr, indent=False)
        return row + 1

    def run_status(run):
        status = str(run.get("status", "unknown"))
        return RUN_STATUS_LABELS.get(status, status)

    def draw_meter(row, x, pct, width, fill_attr, bracket_attr=None):
        """Zeichnet den Inhalt farbig und erlaubt eine gedimmte Sonderzeile."""
        meter = bar(pct, width)
        bracket_attr = (bracket_attr if bracket_attr is not None else
                        colors.get("bar_bracket", colors["structure"]))
        _add(scr, row, x, "[", bracket_attr)
        _add(scr, row, x + 1, meter[1:-1], fill_attr)
        _add(scr, row, x + len(meter) - 1, "]", bracket_attr)
        return meter

    def sensor(row, label, pct, value, detail="", value_attr=None, accent="", accent_attr=None,
               meter_attr=None, label_attr=None, bracket_attr=None):
        x = 0
        _add(scr, row, x, label.ljust(label_w),
             label_attr if label_attr is not None else colors["structure"])
        x += label_w
        attr = _util_color(colors, pct)
        meter = draw_meter(row, x, pct, bar_w,
                           meter_attr if meter_attr is not None else attr,
                           bracket_attr=bracket_attr)
        x += len(meter) + 1
        _add(scr, row, x, value.rjust(7), value_attr if value_attr is not None else attr)
        x += 8
        _add(scr, row, x, detail, colors["secondary"])
        if accent:
            _add(scr, row, x + len(detail), accent, accent_attr or colors["secondary"])
        return row + 1

    def cpu_power_sensor(row, with_detail=True):
        """CPU-Leistung relativ zur Grenze bzw. zur Darstellungsskala (beide Layouts)."""
        power_watt = st.get("cpu_power_watt")
        power_limit = st.get("cpu_power_limit")
        power_pct = (min(100.0, 100.0 * power_watt / power_limit)
                     if power_watt is not None and power_limit and power_limit > 0 else None)
        meter_pct = (power_pct if power_pct is not None else
                     min(100.0, 100.0 * power_watt / CPU_POWER_DISPLAY_SCALE_W)
                     if power_watt is not None else None)
        value = (f"{power_pct:.1f} %" if power_pct is not None else
                 f"{power_watt:.1f} W" if power_watt is not None else "n/a")
        detail = st.get("cpu_power_source") or "keine CPU-Powerquelle"
        if with_detail and power_watt is not None and power_limit and power_limit > 0:
            detail = f"{power_watt:.1f} W / {power_limit:.1f} W  ·  {detail}"
        rapl_status = st.get("rapl_status")
        if power_watt is None and rapl_status == "nicht aktiviert":
            detail += "  ·  x: sudo aktivieren"
        elif power_watt is None and rapl_status:
            detail += f"  ·  {rapl_status}"
        attr = (_util_color(colors, power_pct) if power_pct is not None else
                colors["status_green"] if power_watt is not None else colors["secondary"])
        return sensor(row, "Power", meter_pct, value, detail, value_attr=attr, meter_attr=attr)

    def vram_sensor(row, g):
        vram_pct = g["vram_pct"]
        value = f"{vram_pct:.1f} %" if vram_pct is not None else "n/a"
        detail = f"{g['mem_used']:.0f} / {g['mem_total']:.0f} MiB"
        if is_uma_gpu(g):
            # Fester iGPU-Bereich: hohe Belegung ist normal, daher neutral statt rot.
            uma = colors["context_label"]
            return sensor(row, "VRAM", vram_pct, value, detail + " · iGPU fest",
                          value_attr=uma, meter_attr=uma)
        return sensor(row, "VRAM", vram_pct, value, detail)

    def draw_header(ollama):
        """Zeichnet Identitaet und Dienste als nebeneinanderliegende Statuspunkte."""
        version = ollama["version"] if ollama["ok"] else "?"
        collector_active = st.get("collector_status", "nicht aktiv").startswith("aktiv")
        # Zustand auch ohne Farbe erkennbar: ● läuft, ○ nicht eingerichtet, ✗ Fehler
        collector_missing = st.get("collector_status", "nicht konfiguriert") in ("nicht konfiguriert", "nicht aktiv")
        services = (("Ollama", "ok" if ollama["ok"] else "error"),
                    ("Collector", "ok" if collector_active else "off" if collector_missing else "error"),
                    ("Pi", "ok" if st.get("pi_adapter_active") else "off"),
                    ("Hermes", "ok" if hermes_adapter_status() else "off"))
        icon = tuple(PIXEL_ICON) if isinstance(PIXEL_ICON, (tuple, list)) else (PIXEL_ICON,) * 4
        icon = (icon + (icon[-1],) * 4)[:4]
        for row, pixel in enumerate(icon):
            _add(scr, row, 1, pixel, colors["structure"], indent=False)
        x = 11
        _add(scr, 0, x, f"llmtop {VERSION}", colors["structure"], indent=False)
        _add(scr, 1, x, f"Ollama v{version}", colors["secondary"], indent=False)
        cursor = x
        marks = {"ok": ("●", colors["status_green"]), "off": ("○", colors["secondary"]), "error": ("✗", colors["error"])}
        for index, (label, status) in enumerate(services):
            if index:
                cursor += 2 if w >= 72 else 1
            _add(scr, 2, cursor, *marks[status], indent=False)
            # Abkürzungen halten die Statuszeile auch im Mindestterminal sichtbar.
            text = label if w >= 72 else label[0]
            _add(scr, 2, cursor + 2, text, colors["secondary"], indent=False)
            cursor += 2 + len(text)

    def draw_footer():
        """Zeichnet Navigation grau; Tasten und Steuersymbole bleiben Cyan."""
        interval_text = f"-/+ Intervall {interval:.1f}s"
        interval_x = max(0, w - len(interval_text) - 1)

        def footer_part(value, x):
            _add(scr, h - 1, x, value, colors["secondary"], indent=False)
            for offset, char in enumerate(value):
                is_key = (char in "qrxochsba" and
                          (offset == 0 or value[offset - 1].isspace()) and
                          (offset + 1 == len(value) or value[offset + 1].isspace()))
                if char in "▴▾↑↓↵-/+" or is_key:
                    _add(scr, h - 1, x + offset, char, colors["structure"], indent=False)

        footer_part(fit_footer(FOOTER_ITEMS, max(0, interval_x - 1)), 0)
        footer_part(interval_text, interval_x)

    def context_table_cell(run, model=None):
        used, _limit, pct = context_values(run, model)
        if used is None:
            return "n/a"
        return _context_text(pct, 19)  # volle Breite: 12er-Balken plus Prozentwert

    def history_cell(run, column):
        model = model_for_run(run, oll.get("models", [])) if oll else None
        if column == "zeit":
            value = _time_text(run.get("finished_at"), wide_time)
            return "  " + value if run.get("_history_child") else value
        if column == "quelle":
            return run.get("_source_label") or run_source_label(run)
        if column == "modell":
            return str(run.get("model", "?"))
        if column == "status":
            return run_status(run)
        if column == "tokens":
            used, limit, _pct = context_values(run, model)
            if used is None:
                used = total_tokens(run)
            if used is None:
                output = _token_value(run, "output_tokens")
                # Laufend: bisherige Ausgabe, aus dem Stream geschätzt
                return f"~{compact_tokens(output)}" if output is not None and run.get("tokens_estimated") else "n/a"
            if limit is None:
                return compact_tokens(used)
            used_text = compact_tokens(used)
            if used_text.endswith("k"):
                used_text = used_text[:-1]
            return f"{used_text}/{compact_tokens(limit)}"
        if column == "komp":
            value = _token_value(run, "compactions")
            return str(int(value)) if value is not None else "0"
        if column == "kontext":
            return context_table_cell(run, model)
        if column == "rate":
            rate = token_rate(run)
            return ("~" if run.get("tokens_estimated") else "") + f"{rate:.1f}" if rate is not None else "n/a"
        if column == "dauer":
            return format_duration(live_duration(run))
        if column == "prefill":
            return prefill_cell(run)
        if column == "ttft":
            return ttft_cell(run)
        if column == "wh":
            value = _webui_energy_wh(run)
            return f"{value:.3f} Wh" if value is not None else "n/a" if energy_supported(run) else ""
        return ""

    def current_run_cell(run, column):
        if column == "zeit":
            value = _time_text(run.get("finished_at") or run.get("started_at"), wide_time)
            return "  " + value if run.get("_history_child") else value
        return history_cell(run, column)

    def header_width(name):
        return len(history_header_label(name, st["history_sort"], st["history_desc"]))

    def table_columns(extra_rows=()):
        """Spaltenbreiten aus History (zwischengespeichert) und aktuellen Runs."""
        names = WIDE_COLUMNS if w >= 118 else MID_COLUMNS if w >= 80 else NARROW_COLUMNS
        models_sig = tuple(sorted((str(m.get("name")), m.get("context_length"))
                                  for m in oll.get("models") or []))
        key = (id(history_runs), len(history_runs), st["history_sort"], st["history_desc"],
               wide_time, models_sig, datetime.now().astimezone().date(), names)

        def compute():
            _sorted, groups = grouped_history(st.get("run_history", []), st["history_sort"],
                                              st["history_desc"])
            rows = list(history_runs)
            rows += [dict(g["aggregate"], _source_label="▸ " + g["aggregate"]["_source_label"])
                     for g in groups if g["grouped"]]
            rows += [indented_history_run(run) for g in groups if g["grouped"] for run in g["runs"]]
            return {name: max((len(history_cell(run, name)) for run in rows), default=0)
                    for name in names}
        base = _cached_widths(key, compute)
        widths = {name: max(header_width(name), base[name],
                            max((len(current_run_cell(run, name)) for run in extra_rows), default=0), 1)
                  for name in names}
        return fit_columns(widths, names, max(1, w - 2), header_width)

    def draw_cells(row, run, columns, attr, live=False):
        x = 0
        for name, width in columns:
            if name == "kontext":
                used, _limit, pct = context_values(run, model_for_run(run, oll.get("models", [])))
                if live and used is not None:
                    text = _context_text(pct, width)
                    meter_len = text.find("]") + 1
                    if meter_len:
                        draw_meter(row, x, pct, meter_len - 2, _util_color(colors, pct))
                        _add(scr, row, x + meter_len, text[meter_len:], _util_color(colors, pct))
                    else:
                        _add(scr, row, x, text.ljust(width), _util_color(colors, pct))
                else:
                    text = "n/a" if used is None else _context_text(pct, width)
                    _add(scr, row, x, text[:width].ljust(width),
                         attr if not live else colors["secondary"])
            else:
                text = (current_run_cell if live else history_cell)(run, name)
                cell_attr = (_rate_color(colors, token_rate(run)) if live and name == "rate" else attr)
                if name == "modell" and text_width(text) > width and " ×" in text:
                    # Gruppenanzahl (×N) bleibt sichtbar; gekürzt wird der Modellname.
                    base, count = text.rsplit(" ×", 1)
                    text = _fit(base, max(1, width - len(count) - 2)) + " ×" + count
                _add(scr, row, x, pad_width(_fit(text, width), width), cell_attr)
            x += width + 1

    def draw_history_table(row, max_rows, columns, focused=True):
        items = history_items
        groups = grouped_history(st.get("run_history", []), st["history_sort"], st["history_desc"])[1]
        total = len(history_runs)
        data_rows = max(1, max_rows - 2)
        show_position = len(items) > data_rows and data_rows >= 2
        visible = data_rows - 1 if show_position else data_rows
        max_offset = max(0, len(items) - visible)
        cursor_keys = [item["key"] for item in items]
        cursor_index = cursor_keys.index(st["history_cursor"]) if st.get("history_cursor") in cursor_keys else 0
        offset = min(max(0, st.get("history_offset", 0)), max_offset)
        if items:
            if cursor_index < offset:
                offset = cursor_index
            elif cursor_index >= offset + visible:
                offset = cursor_index - visible + 1
        st["history_offset"] = offset
        row = section(row, f"History ({total}/{DEFAULT_RUN_HISTORY_LIMIT} Runs · {len(groups)} Gruppen)",
                      focused)
        x = 0
        for name, width in columns:
            label = history_header_label(name, st["history_sort"], st["history_desc"])
            attr = colors["structure"] | curses.A_UNDERLINE if name == st["history_sort"] else colors["structure"]
            _add(scr, row, x, label[:width], attr)
            x += width + 1
        row += 1
        line_width = sum(width for _name, width in columns) + len(columns) - 1
        for item in items[offset:offset + visible]:
            active = item["key"] == st.get("history_cursor")
            if item["kind"] == "group":
                group = item["group"]
                marker = "▾" if group["key"] in st.get("history_expanded", set()) else "▸"
                run = dict(group["aggregate"])
                run["_source_label"] = f"{marker} {run['_source_label']}"
            else:
                run = (indented_history_run(item["run"]) if item.get("grouped") else item["run"])
            attr = cursor_attr if active else (colors["group"] if item["kind"] == "group"
                                                else colors["secondary"])
            # Die Zwischenräume brauchen ebenfalls den Cursorhintergrund.
            if active:
                _add(scr, row, 0, " " * line_width, attr)
            draw_cells(row, run, columns, attr)
            row_map[row] = ("history", item["key"])
            row += 1
        if not history_runs:
            _add(scr, row, 0, "Keine abgeschlossenen instrumentierten Runs", colors["secondary"])
            row += 1
        elif show_position:
            _add(scr, row, 0,
                 f"Einträge {offset + 1}-{min(len(items), offset + visible)} von {len(items)} · "
                 f"{total} Runs · {len(groups)} Gruppen", colors["secondary"])
            row += 1
        return row

    def draw_overlays():
        """Zeichnet Detailfenster oder Hilfe über beiden Layouts."""
        if st.get("history_overlay"):
            st["history_overlay_offset"] = draw_history_overlay(
                scr, st["history_overlay"], colors, st.get("history_overlay_offset", 0))
        if st["help"] and not st.get("history_overlay"):
            def short_source(value, limit=28):
                value = str(value or "n/a")
                return value if len(value) <= limit else value[:limit - 1] + "…"

            gpu_sources = ", ".join(
                f"GPU{i} {g.get('source') or 'n/a'}" for i, g in enumerate(st["gpus"])) or "keine"
            power_source = str(st.get("cpu_power_source") or "n/a")
            power_source = (power_source.replace("RAPL (sudo)", "RAPL sudo")
                            .replace("package-", "pkg-"))
            if power_source == "keine CPU-Powerquelle":
                power_source = "n/a"
            temp_source = short_source(st.get("cpu_temp_source"), 18)
            host_source = short_source(host.replace("http://", "").replace("https://", ""), 20)
            power_status = st.get("rapl_status")
            if power_status and power_status != "nicht aktiviert":
                power_source = f"{power_source} · {short_source(power_status, 20)}"
            bw = min(w - 2, 50)
            body_width = max(0, bw - 4)
            key_width = 14  # längste Beschriftung: "Hermes Adapter"
            source_limit = max(8, body_width - key_width - 3)
            control_rows = (
                ("q/Q", "Fenster schließen, Beenden"),
                ("h/H", "Hilfe ein/aus"),
                ("r/R", "Programm neu starten"),
                ("b/B", "Benchmark öffnen"),
                ("o/O", "Onboarding neu starten"),
                ("x/X", "CPU-Power mit sudo"),
                ("c/C", "History löschen"),
                ("+/-", "Intervall ändern"),
                ("a/A", "Fokus Runs/History"),
                ("↑/↓", "Cursor bewegen"),
                ("Bild↑/Bild↓", "Seiten scrollen"),
                ("Pos1", "Erster Eintrag"),
                ("Ende", "Letzter Eintrag"),
                ("Enter", "Details anzeigen"),
                ("Esc", "Details/Hilfe schließen"),
                ("Leertaste", "Gruppe auf/zu"),
                ("←/→", "Gruppe zu/auf"),
                ("Tab/Shift-Tab", "Sortierspalte"),
                ("s/S", "Sortierrichtung"),
                ("Maus", "Rad scrollt, Klick wählt/öffnet"),
            )
            collector_source = short_source(st.get("collector_status", "nicht aktiv"), source_limit)
            pi_source = "installiert" if st.get("pi_adapter_active") else "nicht installiert"
            source_rows = (
                ("CPU Power", power_source),
                ("CPU Temp", temp_source),
                ("CPU/RAM", "/proc/stat + meminfo"),
                ("GPU", short_source(gpu_sources, source_limit)),
                ("Ollama", host_source),
                ("Collector", collector_source),
                ("Pi Adapter", pi_source),
                ("Hermes Adapter", "installiert" if hermes_adapter_status() else "nicht installiert"),
            )
            box = [("Bedienung", colors["structure"])]
            box.extend((f"  {key:<{key_width}} {action}", colors["secondary"])
                       for key, action in control_rows)
            box.append(("Sensorquellen", colors["structure"]))
            box.extend((f"  {label:<{key_width}} {short_source(source, source_limit)}",
                        colors["secondary"]) for label, source in source_rows)
            # Passt die Hilfe nicht (Kompaktansicht), entfallen zuerst die
            # Sensorquellen, danach werden die Tastenzeilen gekürzt.
            if len(box) + 2 > h - 2:
                box = box[:1 + len(control_rows)]
            if len(box) + 2 > h - 2:
                box = box[:max(1, h - 5)] + [("  … Fenster vergrößern", colors["secondary"])]
            bh = len(box) + 2
            y0 = max(1, (h - bh) // 2)
            x0 = max(0, (w - bw) // 2)
            if bw >= 8 and y0 + bh <= h - 1:
                inner_width = bw - 2
                title = " Hilfe · Esc schließt "
                top = "╭" + title + "─" * max(0, inner_width - len(title)) + "╮"
                bottom = "╰" + "─" * inner_width + "╯"
                _add(scr, y0, x0, top[:bw], colors["structure"], indent=False)
                for j, (text, attr) in enumerate(box, 1):
                    body = text[:max(0, inner_width - 2)].ljust(max(0, inner_width - 2))
                    _add(scr, y0 + j, x0, "│ " + body + " │", attr, indent=False)
                    _add(scr, y0 + j, x0, "│", colors["structure"], indent=False)
                    _add(scr, y0 + j, x0 + bw - 1, "│", colors["structure"], indent=False)
                _add(scr, y0 + bh - 1, x0, bottom[:bw], colors["structure"], indent=False)

    cpu = st["cpu"]
    cpu_value = f"{cpu:.1f} %" if cpu is not None else "n/a"
    ram_pct, ram_total, ram_avail = st["ram"]
    ram_value = f"{ram_pct:.1f} %" if ram_pct is not None else "n/a"

    if h < 26:
        draw_header(oll)
        row = section(4, "System · Werte veraltet" if st.get("sample_error") else "System")
        row = sensor(row, "CPU", cpu, cpu_value)
        row = cpu_power_sensor(row, with_detail=False)
        row = sensor(row, "RAM", ram_pct, ram_value)
        row = section(row, "GPU")
        index, g = primary_gpu(st["gpus"])
        if g is None:
            _add(scr, row, 0, st["gpu_err"] or "Keine GPU-Daten", colors["secondary"])
            row += 1
        else:
            # Wichtigste GPU (eigene Karte, sonst iGPU) samt VRAM; ab 24 Zeilen auch eine zweite.
            shown = [(index, g)] + [(i, other) for i, other in enumerate(st["gpus"]) if i != index]
            for index, g in shown[:2 if h >= 24 else 1]:
                util, vram = g["util"], g.get("vram_pct")
                vram_attr = (colors["context_label"] if is_uma_gpu(g) else _util_color(colors, vram))
                row = sensor(row, f"GPU{index}", util,
                             f"{util:d} %" if util is not None else "schläft" if g.get("asleep") else "n/a",
                             "VRAM " if vram is not None else "",
                             accent=f"{vram:.0f} %" if vram is not None else "", accent_attr=vram_attr)
        loaded = list(oll.get("models") or []) + list((st.get("strata") or {}).get("models") or [])
        model_text = f"Geladene Modelle: {len(loaded)}"
        cloud_count = len(pi_cloud_models(displayed_runs, oll.get("models", [])))
        if cloud_count:
            model_text += f" + {cloud_count} Pi-Cloud"
        if loaded:
            model_text += "  ·  " + ", ".join(str(m.get("name", "?")) for m in loaded)
        source_order = ("pi", "open-webui", "hermes", "ollama-cli", "bench")
        compact_groups = [(source, [item for item in displayed_runs if item.get("source") == source])
                          for source in source_order]
        compact_groups = [(source, items) for source, items in compact_groups if items]
        if not compact_groups:
            _add(scr, row, 0, _fit(model_text + ("" if loaded else "  ·  Keine instrumentierten Runs"), w - 3),
                 colors["secondary"])
            row += 1
        else:
            _add(scr, row, 0, _fit(model_text, w - 3), colors["secondary"])
            row += 1
            # Jede vorhandene Quelle erhält exakt eine Kurzzeile.
            for source, items in compact_groups[:max(1, h - row - 2)]:
                active = [item for item in items if item.get("status") not in ("completed", "error", "cancelled")]
                finished = len(items) - len(active)
                text = f"{source_label(source)}  aktiv {len(active)} · Ergebnis {finished}"
                if len(items) == 1:
                    text += f"  {items[0].get('model', '?')} · {run_status(items[0])}"
                _add(scr, row, 0, text, colors["secondary"])
                row += 1
        if row < h - 2:
            draw_history_table(row, h - row - 1, table_columns())
        draw_footer()
        draw_overlays()
        scr.refresh()
        return

    def model_card(row, model, meta_x, one_line=False):
        details = model.get("details") or {}
        size = max(0, model.get("size") or 0)
        vram = max(0, min(size, model.get("size_vram") or 0)) if size else 0
        cpu_mem = max(0, size - vram)
        gpu_pct = 100.0 * vram / size if size else None
        name = str(model.get("name", "?"))
        if model.get("vram_measured") is False:
            gpu_pct = None  # VRAM nicht messbar oder unplausibel gemeldet: nicht als Wert ausgeben
        unload = unload_attr = None
        exp = model.get("expires_at")
        if exp:
            try:
                dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                secs = int((dt - datetime.now(dt.tzinfo)).total_seconds())
                unload = unload_text(secs)
                unload_attr = (colors["error"] if secs < 0 else colors["status_yellow"] if secs < 300
                               else colors["secondary"])
            except (AttributeError, TypeError, ValueError):
                unload = None
        meta_fields = [(0, str(details.get("parameter_size", "-"))),
                       (8, str(details.get("quantization_level", "-")))]
        if one_line:
            meta_fields.append((20, f"GPU {gpu_pct:.0f} %" if gpu_pct is not None else "GPU n/a"))
        else:
            meta_fields += [(20, f"ctx {model.get('context_length') or '-'}"),
                            (32, str(model.get("runner", "-")))]
        # Lange Angaben (Strata: Familie und Quantisierung) schieben die folgenden Spalten nach rechts.
        placed, next_free = [], 0
        for offset, value in meta_fields:
            offset = max(offset, next_free)
            placed.append((offset, value))
            next_free = offset + len(value) + 2
        meta_fields = placed
        while len(meta_fields) > 1 and meta_x + meta_fields[-1][0] + len(meta_fields[-1][1]) > w - 2:
            meta_fields.pop()
        unload_x = w - len(unload) - 2 if unload else w
        # Runner bzw. Kontext entfallen, bevor sie sich mit der Entladezeit überschneiden.
        while unload and len(meta_fields) > 2 and meta_x + meta_fields[-1][0] + len(meta_fields[-1][1]) + 2 > unload_x:
            meta_fields.pop()
        unload_inline = unload and meta_x + meta_fields[-1][0] + len(meta_fields[-1][1]) + 2 <= unload_x
        _add(scr, row, 0, name, colors["model_name"])
        for offset, value in meta_fields:
            attr = (_offload_color(colors, gpu_pct) if one_line and value.startswith("GPU")
                    else colors["secondary"])
            _add(scr, row, meta_x + offset, value, attr)
        if unload_inline:
            _add(scr, row, max(2, unload_x), unload, unload_attr)
        if one_line:
            return row + 1
        row += 1
        x = 0
        _add(scr, row, x, "VRAM/RAM ".ljust(label_w), colors["structure"])
        x += label_w
        bracket_attr = colors.get("bar_bracket", colors["structure"])
        if gpu_pct is None:
            _add(scr, row, x, "[", bracket_attr)
            _add(scr, row, x + 1, " " * bar_w, colors["secondary"])
            _add(scr, row, x + bar_w + 1, "]", bracket_attr)
        else:
            gpu_width = max(0, min(bar_w, int(round(gpu_pct * bar_w / 100.0))))
            # Strata teilt große Modelle absichtlich auf: keine Warnfarbe
            split_attr = colors["structure"] if model.get("backend") == "strata" else _offload_color(colors, gpu_pct)
            gpu_attr = split_attr
            _add(scr, row, x, "[", bracket_attr)
            _add(scr, row, x + 1, "#" * gpu_width, gpu_attr)
            _add(scr, row, x + 1 + gpu_width, "·" * (bar_w - gpu_width), colors["secondary"])  # RAM-Anteil
            _add(scr, row, x + bar_w + 1, "]", bracket_attr)
        x += len(bar(None, bar_w)) + 1
        if gpu_pct is None:
            sizes = (f"{cpu_mem / (1024 ** 2):.0f} MiB RAM · VRAM n/a" if size else "VRAM/RAM n/a")
            _add(scr, row, x, "n/a".rjust(7), colors["secondary"])
        else:
            sizes = (f"{vram / (1024 ** 2):.0f} MiB VRAM · "
                     f"{cpu_mem / (1024 ** 2):.0f} MiB RAM")
            if model.get("size_estimated"):
                sizes += " · am Prozess gemessen"
            _add(scr, row, x, f"{gpu_pct:.0f} %".rjust(7), split_attr)
        _add(scr, row, x + 8, sizes, colors["secondary"])
        if unload and not unload_inline and x + 8 + len(sizes) + 2 <= unload_x:
            _add(scr, row, unload_x, unload, unload_attr)
        return row + 1

    draw_header(oll)
    gap = 1 if h >= 44 else 0
    row = section(4, "System · Werte veraltet" if st.get("sample_error") else "System")
    cpu_temp = st["cpu_temp"]
    cpu_detail = f"{cpu_name()}  •  {cpu_count()} Kerne  ·  Temp "
    cpu_accent = f"{cpu_temp:.1f} °C" if cpu_temp is not None else "n/a"
    row = sensor(row, "CPU", cpu, cpu_value, cpu_detail, accent=cpu_accent,
                 accent_attr=_temp_color(colors, cpu_temp))
    row = cpu_power_sensor(row)
    ram_detail = (f"{ram_avail:.1f} / {ram_total:.1f} GiB frei"
                  if ram_total is not None and ram_avail is not None else "")
    row = sensor(row, "RAM", ram_pct, ram_value, ram_detail)
    row += gap
    row = section(row, "GPU")
    if st["gpu_err"]:
        _add(scr, row, 0, st["gpu_err"], colors["status_yellow"])
        row += 1
    for i, g in enumerate(st["gpus"]):
        util = g["util"]
        util_value = f"{util:d} %" if util is not None else "schläft" if g.get("asleep") else "n/a"
        temp_c = g.get("temp_c")
        gpu_name = g["name"].replace("NVIDIA GeForce ", "NVIDIA ").replace(" Laptop GPU", "")
        if g.get("asleep"):
            row = sensor(row, f"GPU{i}", util, util_value, f"{gpu_name}  ·  Stromsparmodus, wird nicht geweckt")
            continue
        row = sensor(row, f"GPU{i}", util, util_value, f"{gpu_name}  ·  Temp ",
                     accent=f"{temp_c:.1f} °C" if temp_c is not None else "n/a",
                     accent_attr=_temp_color(colors, temp_c))
        if g["mem_total"] is not None and g["mem_used"] is not None:
            row = vram_sensor(row, g)
        # Die AMD-APU liefert denselben Wert wie die CPU-Power; dann keine Doppelzeile.
        if g.get("power_scope") == "cpu" and st.get("cpu_power_watt") is not None:
            continue
        if g["power_watt"] is not None or g.get("power_scope") == "cpu":
            power_attr = colors["secondary"] if g.get("power_scope") == "cpu" else None
            if g["power_watt"] is None:
                power_pct, power_value, power_detail = None, "n/a", "keine GPU-Powerquelle"
            else:
                limit = g.get("power_limit")
                if limit and limit > 0:
                    power_pct = min(100.0, 100.0 * g["power_watt"] / limit)
                    power_value = f"{power_pct:.1f} %"
                    power_detail = f"{g['power_watt']:.1f} W / {limit:.0f} W"
                else:
                    power_pct = min(100.0, 100.0 * g["power_watt"] / GPU_POWER_DISPLAY_SCALE_W)
                    power_value = f"{g['power_watt']:.1f} W"
                    power_detail = "keine Leistungsgrenze"
            row = sensor(row, "Power", power_pct, power_value, power_detail,
                         value_attr=power_attr, meter_attr=power_attr,
                         label_attr=power_attr, bracket_attr=power_attr)
    row += gap

    # ---- Inhalte der unteren Bereiche vorbereiten, dann Höhen verteilen ----
    ollama_down = not oll["ok"] or bool(oll["error"])
    local_models = list(oll.get("models") or []) if not ollama_down else []
    local_models += list((st.get("strata") or {}).get("models") or [])  # Strata wie geladene Ollama-Modelle
    cloud_models = pi_cloud_models(displayed_runs, oll.get("models", []))
    final_statuses = ("completed", "error", "cancelled")

    def current_run_sort_key(run):
        """Sortiert aktuelle Runs unveränderlich nach ihrer Startzeit."""
        stamp = _parse_time(run.get("started_at") or run.get("finished_at"))
        return (stamp or datetime.min.replace(tzinfo=timezone.utc),
                str(run.get("source", "")), str(run.get("run_id", "")))

    sources = ["pi", "open-webui", "hermes"]
    sources.extend(sorted({run.get("source", "legacy") for run in displayed_runs
                           if run.get("source") not in sources}))
    groups = []
    for source in sources:
        source_runs = sorted((run for run in displayed_runs if run.get("source") == source),
                             key=current_run_sort_key)
        identity_groups = {}
        for run in source_runs:
            identity_groups.setdefault(run_group_key(run), []).append(run)
        for identity_runs in identity_groups.values():
            running = [run for run in identity_runs if run.get("status") not in final_statuses]
            finished = [run for run in identity_runs if run.get("status") in final_statuses]
            groups.append((source, identity_runs[0], running, finished))
    # Laufende und abgeschlossene Runs bleiben in Startreihenfolge, damit ein
    # Abschluss keine Zeile verschiebt.
    grouped_runs = [(index, run) for index, (_s, _i, running, finished) in enumerate(groups)
                    for run in sorted(running + finished, key=current_run_sort_key)]

    avail = h - 1 - row - 2 * gap
    models_need = 1 + (1 if not local_models and not cloud_models else 0) + 2 * len(local_models) + len(cloud_models)
    if ollama_down and not local_models:
        models_need = 2 + len(cloud_models)
    runs_need = 1 + (1 + len(groups) + len(grouped_runs) if grouped_runs else 1)
    hist_min = 2 + min(3, max(1, len(history_items))) + (1 if len(history_items) > 3 else 0)
    models_rows = max(2, min(models_need, avail - hist_min - min(runs_need, 3)))
    runs_rows = max(2, min(runs_need, 13, avail - hist_min - models_rows))
    hist_rows = max(3, avail - models_rows - runs_rows)

    # ---- Geladene Modelle ----
    end = row + models_rows
    row = section(row, "Geladene Modelle")
    names = [len(str(m.get("name", "?"))) for m in local_models] + [len(e["model"]) for e in cloud_models]
    model_meta_x = max(16, ((max(names or [0]) + 9) // 8) * 8)
    if ollama_down and not local_models:
        _add(scr, row, 0, oll["error"] or "Ollama nicht erreichbar", colors["error"])
        row += 1
    elif not local_models and not cloud_models:
        _add(scr, row, 0, "Kein Modell geladen (/api/ps ist leer)", colors["secondary"])
        row += 1
    lines_left = end - row
    one_line = 2 * len(local_models) + len(cloud_models) > lines_left
    shown = 0
    for model in local_models:
        needed = 1 if one_line else 2
        hidden_after = len(local_models) - shown - 1 + len(cloud_models)
        if end - row < needed + (1 if hidden_after else 0):
            break
        row = model_card(row, model, model_meta_x, one_line=one_line)
        shown += 1
    shown_cloud = 0
    if shown == len(local_models):
        for entry in cloud_models:
            hidden_after = len(cloud_models) - shown_cloud - 1
            if end - row < 1 + (1 if hidden_after else 0):
                break
            _add(scr, row, 0, entry["model"], colors["model_name"])
            limit = entry.get("context_limit")
            state = "aktiv" if entry["active"] else "bereit"
            for offset, value, attr in (
                    (0, entry["family"] or "Cloud", colors["structure"]),
                    (8, entry["provider"][:11], colors["secondary"]),
                    (20, f"ctx {limit if limit else '-'}", colors["secondary"]),
                    (32, f"Pi · {state}",
                     colors["status_green"] if entry["active"] else colors["secondary"])):
                _add(scr, row, model_meta_x + offset, value, attr)
            row += 1
            shown_cloud += 1
    hidden = (len(local_models) - shown) + (len(cloud_models) - shown_cloud)
    if hidden and row < end:
        if shown + shown_cloud == 0:
            names_text = ", ".join(str(m.get("name", "?")) for m in local_models) or ", ".join(
                e["model"] for e in cloud_models)
            text = f"{hidden} Modell{'e' if hidden != 1 else ''} geladen: {names_text}"
        else:
            text = f"… {hidden} weitere{'s' if hidden == 1 else ''} Modell{'e' if hidden != 1 else ''} (Fenster vergrößern)"
        _add(scr, row, 0, _fit(text, w - 3), colors["secondary"])
        row += 1
    row = end + gap

    # ---- Aktuelle Runs ----
    columns = table_columns([run for _index, run in grouped_runs])
    end = row + runs_rows
    row = section(row, "Aktuelle Runs", focused=run_focus)
    if grouped_runs:
        body = end - row - 1  # minus Spaltenkopf

        def take(start, room):
            used, chosen, last_group = 0, [], None
            for group_index, run in grouped_runs[start:]:
                cost = 1 + (1 if group_index != last_group else 0)
                if used + cost > room:
                    break
                used += cost
                chosen.append((group_index, run))
                last_group = group_index
            return chosen

        visible = take(min(st.get("run_offset", 0), len(grouped_runs) - 1), body)
        scrolling = len(visible) < len(grouped_runs)
        if scrolling:
            room = max(1, body - 1)
            max_offset = len(grouped_runs) - 1
            while max_offset > 0 and len(take(max_offset - 1, room)) == len(grouped_runs) - max_offset + 1:
                max_offset -= 1
            st["run_offset"] = min(max(0, st.get("run_offset", 0)), max_offset)
            visible = take(st["run_offset"], room)
        else:
            st["run_offset"] = 0
        x = 0
        for name, width in columns:
            _add(scr, row, x, history_header_label(name, None, False)[:width], colors["structure"])
            x += width + 1
        row += 1
        last_group = None
        for group_index, run in visible:
            if group_index != last_group:
                source, identity, running, finished = groups[group_index]
                label = f"{source_label(source)} · {run_identity_label(identity)}"
                _add(scr, row, 0, f"{label} (aktiv {len(running)} · Ergebnis {len(finished)})",
                     colors["group"] | curses.A_UNDERLINE)
                row_map[row] = ("runs", None)
                row += 1
                last_group = group_index
            draw_cells(row, run, columns, colors["structure"], live=True)
            row_map[row] = ("runs", None)
            row += 1
        if scrolling:
            _add(scr, row, 0, f"Runs {st['run_offset'] + 1}-{st['run_offset'] + len(visible)} von "
                              f"{len(grouped_runs)}  ·  a/↑↓ scrollen", colors["secondary"])
            row += 1
    else:
        st["run_offset"] = 0
        _add(scr, row, 0, "Keine instrumentierten Requests", colors["secondary"])
        row += 1
    row = end + gap
    draw_history_table(row, min(hist_rows, h - 1 - row), columns, focused=not run_focus)

    draw_footer()
    draw_overlays()
    scr.refresh()



def _run_tui(host, interval, use_nvidia, version, pixel_icon, pi_adapter_active=False,
             collector=None):
    """Fuehrt curses im Hauptthread und die Erfassung im Hintergrund aus."""
    global VERSION, PIXEL_ICON
    VERSION = version
    PIXEL_ICON = pixel_icon
    # Ein vom Aufrufer übergebener Collector läuft beim Wechsel in den Benchmark
    # weiter, damit Adapter-Ereignisse währenddessen nicht verloren gehen.
    owns_collector = collector is None
    if collector is None:
        collector = CollectorService()
        collector.start()
    state = {"colors": None, "help": False, "prev_cpu": read_cpu_totals(),
             "ollama": {"ok": False, "version": None, "models": [], "error": "Messung"},
             "strata": {"ok": False, "available": False, "models": [], "error": None},
             "cpu": None, "cpu_power_watt": None, "cpu_power_limit": None,
             "cpu_power_source": "keine CPU-Powerquelle",
             "rapl_reader": None, "rapl_status": "nicht aktiviert",
             "cpu_temp": None, "cpu_temp_source": None,
             "gpus": [], "gpu_err": None, "ram": (None, None, None), "sample_error": None,
             "history_ok": None, "runs": [], "run_history": [],
             "collector_status": collector.status(), "pi_adapter_active": pi_adapter_active,
             "history_sort": "zeit", "history_desc": True, "history_offset": 0,
             "history_cursor": None, "history_expanded": set(), "history_generation": 0,
             "history_overlay": None, "history_overlay_offset": 0,
             "run_offset": 0,
             "run_focus": False, "generation": 0, "_row_map": {}}
    lock = threading.Lock()
    stop = threading.Event()
    refresh = threading.Event()
    ollama_refresh = threading.Event()
    ollama_ready = threading.Event()
    last_history_write = None

    def request_refresh():
        refresh.set()
        ollama_refresh.set()

    def sample_ollama():
        # Eigener Thread: ein langsamer Ollama-Server darf CPU-, RAM- und
        # GPU-Werte nicht verzögern.
        while not stop.is_set():
            result = collect_ollama(host)
            with lock:
                state["ollama"] = result
                state["generation"] += 1
                delay = interval
            ollama_ready.set()
            ollama_refresh.wait(max(0.2, delay))
            ollama_refresh.clear()

    def sample_strata():
        # Eigener Thread: strata-CLI und Prozessmessung dürfen weder Sensoren noch Ollama bremsen.
        while not stop.is_set():
            result = collect_strata()
            with lock:
                state["strata"] = result
                state["generation"] += 1
                delay = interval
            if not result["available"]:
                break  # kein strata-CLI: nicht erneut suchen
            stop.wait(max(1.0, delay))

    history_signature = None

    def history_stamp(models):
        """Dateistand der Run-History plus geladene Modelle (für den Kontext-Nachtrag)."""
        try:
            stat = os.stat(run_history_path())
            file_sig = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            file_sig = None
        return file_sig, tuple(sorted((str(m.get("name")), m.get("context_length"))
                                      for m in models or [] if isinstance(m, dict)))

    def sample():
        """Erfassungsschleife; ein Fehler markiert die Werte als veraltet, statt sie einzufrieren."""
        while not stop.is_set():
            try:
                sample_loop()
            except Exception as exc:
                log.warning("Sensorerfassung fehlgeschlagen: %s", exc, exc_info=True)
                with lock:
                    state["sample_error"] = f"{type(exc).__name__}: {exc}"[:120]
                    state["generation"] += 1
                stop.wait(max(1.0, interval))

    def sample_loop():
        nonlocal interval, last_history_write, history_signature
        while not stop.is_set():
            with lock:
                history_generation = state["history_generation"]
            if last_history_write is None:
                # Erster Durchlauf: kurz auf die erste Ollama-Antwort warten,
                # damit der erste History-Snapshot Modelldaten enthält.
                ollama_ready.wait(0.5)
            with lock:
                ollama = state["ollama"]
            runs = load_run_events()
            # Die History (bis 2000 Runs) nur neu einlesen, wenn sich Datei oder
            # geladene Modelle geändert haben; sonst bleibt die Liste (und ihr Cache) gleich.
            signature = history_stamp(ollama.get("models", []))
            run_history = None
            if signature != history_signature or history_generation != state.get("_loaded_generation"):
                run_history = load_run_history()
                backfill_context_limits(run_history, ollama.get("models", []))
                history_signature = signature
            gpus, gpu_err = collect_gpus(use_nvidia)
            with lock:
                rapl_reader = state.get("rapl_reader")
            cpu_power = collect_cpu_power(rapl_reader, gpus)
            cur = read_cpu_totals()
            with lock:
                previous = state["prev_cpu"]
            cpu = cpu_percent(previous, cur)
            ram = get_ram_pct()
            cpu_temp, cpu_temp_source = cpu_temperature()
            now = time.monotonic()
            if (last_history_write is None
                    or now - last_history_write >= HISTORY_WRITE_INTERVAL):
                history_ok = write_history(snapshot_record(
                    host, ollama, cpu, ram, gpus, gpu_err, runs[0] if runs else None,
                    cpu_power))
                last_history_write = now
            else:
                with lock:
                    history_ok = state["history_ok"]
            with lock:
                state.update({"runs": runs, "sample_error": None,
                              "gpus": gpus, "gpu_err": gpu_err, "prev_cpu": cur,
                              "cpu": cpu, "ram": ram,
                              "cpu_power_watt": cpu_power.get("watt"),
                              "cpu_power_limit": cpu_power.get("limit"),
                              "cpu_power_source": cpu_power.get("source"),
                              "cpu_temp": cpu_temp,
                              "cpu_temp_source": cpu_temp_source, "history_ok": history_ok,
                              "collector_status": collector.status()})
                if run_history is not None and history_generation == state["history_generation"]:
                    state["run_history"] = run_history
                    state["_loaded_generation"] = history_generation
                state["generation"] += 1
                delay = interval
            refresh.wait(max(0.2, delay))
            refresh.clear()

    worker = threading.Thread(target=sample, name="llmtop-sampler", daemon=True)
    ollama_worker = threading.Thread(target=sample_ollama, name="llmtop-ollama", daemon=True)
    worker.start()
    ollama_worker.start()
    threading.Thread(target=sample_strata, name="llmtop-strata", daemon=True).start()

    def activate_rapl(scr):
        """Authentifiziert sudo sichtbar und startet den begrenzten Helper."""
        with lock:
            if state.get("rapl_reader") is not None:
                state["rapl_status"] = "bereits aktiv"
                return
            state["rapl_status"] = "Authentifizierung läuft"
        sudo = shutil.which("sudo")
        suspended = False
        try:
            if os.geteuid() != 0 and not sudo:
                raise OSError("sudo nicht gefunden")
            curses.def_prog_mode()
            curses.endwin()
            suspended = True
            print("llmtop: privilegierten RAPL-Leser aktivieren (sudo -v)", flush=True)
            if os.geteuid() != 0:
                result = subprocess.run([sudo, "-v"], timeout=120)
                if result.returncode != 0:
                    raise PermissionError("sudo-Authentifizierung abgelehnt")
            script = os.path.join(os.path.dirname(__file__), "llmtop.py")
            reader = PrivilegedRaplReader.start(script)
            with lock:
                state["rapl_reader"] = reader
                state["rapl_status"] = "aktiviert, Messung folgt"
            print("llmtop: RAPL-Leser aktiviert; zurück zur TUI.", flush=True)
        except (OSError, PermissionError, subprocess.SubprocessError) as exc:
            with lock:
                state["rapl_status"] = f"Fehler: {exc}"
            log.warning("RAPL-Leser nicht aktiviert: %s", exc, exc_info=True)
            print(f"llmtop: RAPL-Leser nicht aktiviert: {exc}", file=sys.stderr, flush=True)
        finally:
            if suspended:
                try:
                    curses.reset_prog_mode()
                    scr.keypad(True)
                    scr.clear()
                    scr.refresh()
                except curses.error:
                    pass

    def confirm_clear_history(scr, count):
        """Verlangt eine explizite Bestätigung vor dem Löschen der History."""
        return confirm_action(scr, f"{count} Runs löschen? Sicherung in runs.jsonl.bak [j/N]")

    def confirm_action(scr, prompt):
        """Zeigt eine Bestätigungsfrage am unteren Bildschirmrand."""
        h, w = scr.getmaxyx()
        row = max(0, h - 2)
        try:
            scr.move(row, 0)
            scr.clrtoeol()
            scr.addstr(row, 0, prompt[:max(0, w - 1)], state["colors"]["error"])
            scr.refresh()
            scr.timeout(-1)
            return scr.getch() in (ord("j"), ord("J"), ord("y"), ord("Y"))
        except curses.error:
            return False
        finally:
            scr.timeout(250)
            try:
                scr.move(row, 0)
                scr.clrtoeol()
                scr.refresh()
            except curses.error:
                pass

    def open_selected():
        """Öffnet das Detailfenster zum History-Cursor (Enter oder Doppelklick)."""
        _sorted, items = normalize_history_state(state)
        selected = next((item for item in items if item["key"] == state.get("history_cursor")), None)
        if not selected:
            return
        group = selected.get("group")
        if group is None:
            group = next((candidate for candidate in grouped_history(
                state.get("run_history", []), state.get("history_sort", "zeit"),
                state.get("history_desc", True))[1]
                if candidate["key"] == selected.get("group_key")), None)
        if group:
            state["history_overlay"] = {"group": group}
            state["history_overlay_offset"] = 0

    def handle_mouse():
        """Mausrad scrollt, Klick wählt eine History-Zeile, erneuter Klick öffnet sie."""
        try:
            _id, _x, y, _z, bstate = curses.getmouse()
        except curses.error:
            return
        wheel_up = bstate & getattr(curses, "BUTTON4_PRESSED", 0)
        wheel_down = bstate & getattr(curses, "BUTTON5_PRESSED", 0x200000)
        target = state.get("_row_map", {}).get(y)
        if state.get("history_overlay"):
            if wheel_up or wheel_down:
                state["history_overlay_offset"] = max(
                    0, state.get("history_overlay_offset", 0) + (-3 if wheel_up else 3))
            return
        if wheel_up or wheel_down:
            delta = -3 if wheel_up else 3
            if target and target[0] == "runs":
                state["run_offset"] = max(0, state["run_offset"] + delta)
                return
            _sorted, items = normalize_history_state(state)
            if items:
                keys = [item["key"] for item in items]
                index = keys.index(state["history_cursor"]) if state["history_cursor"] in keys else 0
                state["history_cursor"] = keys[max(0, min(len(keys) - 1, index + delta))]
            return
        if not target or target[0] != "history":
            return
        state["run_focus"] = False
        double = bstate & getattr(curses, "BUTTON1_DOUBLE_CLICKED", 0)
        if target[1] == state.get("history_cursor") or double:
            state["history_cursor"] = target[1]
            if target[1][0] == "group" and not double:
                group_key = target[1][1]
                state["history_expanded"].symmetric_difference_update({group_key})
            else:
                open_selected()
        else:
            state["history_cursor"] = target[1]

    def session(scr):
        nonlocal interval
        curses.curs_set(0)
        scr.keypad(True)
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)  # Esc schließt sofort statt nach 1 s
        try:
            curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_DOUBLE_CLICKED
                             | getattr(curses, "BUTTON4_PRESSED", 0)
                             | getattr(curses, "BUTTON5_PRESSED", 0x200000))
            curses.mouseinterval(200)
        except curses.error:
            pass
        with lock:
            state["colors"] = _init_colors()
        last_generation, last_draw, dirty = None, 0.0, True
        while True:
            with lock:
                generation = state["generation"]
            now = time.monotonic()
            # Nur neu zeichnen bei neuen Daten, Tastendruck oder einmal je Sekunde
            # (laufende Dauer, Entladezeit); sonst bleibt die CPU im Leerlauf.
            if dirty or generation != last_generation or now - last_draw >= 1.0:
                with lock:
                    view = dict(state)
                _draw(scr, view, host, interval)
                with lock:
                    state["history_offset"] = view.get("history_offset", 0)
                    state["history_cursor"] = view.get("history_cursor")
                    state["history_expanded"] = view.get("history_expanded", set())
                    # Beim Zeichnen begrenzte Scrollstände zurückschreiben, damit
                    # nach Überscrollen keine Tastendrücke wirkungslos bleiben.
                    state["run_offset"] = view.get("run_offset", 0)
                    state["history_overlay_offset"] = view.get("history_overlay_offset", 0)
                    state["_row_map"] = view.get("_row_map", {})
                last_generation, last_draw, dirty = generation, now, False
            scr.timeout(250)
            key = scr.getch()
            if key == -1:
                continue
            dirty = True
            if key == curses.KEY_MOUSE:
                with lock:
                    handle_mouse()
                continue
            if key in (ord("q"), ord("Q"), 27):
                # Erst ein offenes Fenster schließen; beenden nur mit q ohne Fenster.
                with lock:
                    open_window = bool(state.get("history_overlay") or state["help"])
                    state.update(history_overlay=None, history_overlay_offset=0, help=False)
                if open_window or key == 27:
                    continue
                return 0
            if key in (ord("r"), ord("R")):
                return "reload"
            if key in (ord("b"), ord("B")):
                return "bench"
            if key in (ord("o"), ord("O")):
                if confirm_action(scr, "Onboarding wirklich neu starten? [j/N]"):
                    return "onboarding"
                continue
            if key in (ord("x"), ord("X")):
                activate_rapl(scr)
                request_refresh()
                continue
            if key in (ord("c"), ord("C")):
                with lock:
                    count = len(state["run_history"])
                if confirm_clear_history(scr, count) and clear_run_history():
                    with lock:
                        state["run_history"] = []
                        state["history_offset"] = 0
                        state["history_cursor"] = None
                        state["history_expanded"].clear()
                        state["history_generation"] += 1
                    request_refresh()
                continue
            with lock:
                normalize_history_state(state)
                if state.get("history_overlay"):
                    if key in (10, 13, getattr(curses, "KEY_ENTER", 343), 27, ord(" ")):
                        state["history_overlay"] = None
                        state["history_overlay_offset"] = 0
                    elif key in (curses.KEY_UP, curses.KEY_DOWN,
                                  curses.KEY_PPAGE, curses.KEY_NPAGE):
                        delta = {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                                 curses.KEY_PPAGE: -5, curses.KEY_NPAGE: 5}[key]
                        state["history_overlay_offset"] = max(
                            0, state.get("history_overlay_offset", 0) + delta)
                    elif key in (curses.KEY_HOME, curses.KEY_END):
                        state["history_overlay_offset"] = 0 if key == curses.KEY_HOME else 10 ** 6
                    continue
                if key in (ord("h"), ord("H")):
                    state["help"] = not state["help"]
                elif key in (ord("+"), ord("=")):
                    interval = min(60.0, interval * 2)
                    request_refresh()
                elif key == ord("-"):
                    interval = max(0.2, interval / 2)
                    request_refresh()
                elif key in (ord("a"), ord("A")):
                    state["run_focus"] = not state["run_focus"]
                elif key == 9:
                    index = HISTORY_COLUMNS.index(state["history_sort"])
                    state["history_sort"] = HISTORY_COLUMNS[(index + 1) % len(HISTORY_COLUMNS)]
                    state["history_offset"] = 0
                    state["history_cursor"] = None
                elif key == curses.KEY_BTAB:
                    index = HISTORY_COLUMNS.index(state["history_sort"])
                    state["history_sort"] = HISTORY_COLUMNS[(index - 1) % len(HISTORY_COLUMNS)]
                    state["history_offset"] = 0
                    state["history_cursor"] = None
                elif key in (ord("s"), ord("S")):
                    state["history_desc"] = not state["history_desc"]
                    state["history_offset"] = 0
                    state["history_cursor"] = None
                elif key in (10, 13, getattr(curses, "KEY_ENTER", 343)):
                    if not state["run_focus"]:
                        open_selected()
                elif key == ord(" "):
                    if not state["run_focus"]:
                        _sorted, items = normalize_history_state(state)
                        selected = next((item for item in items
                                         if item["key"] == state.get("history_cursor")), None)
                        if selected and selected["kind"] == "group":
                            group_key = selected["group"]["key"]
                            if group_key in state["history_expanded"]:
                                state["history_expanded"].discard(group_key)
                            else:
                                state["history_expanded"].add(group_key)
                elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
                    if not state["run_focus"]:
                        _sorted, items = normalize_history_state(state)
                        selected = next((item for item in items
                                         if item["key"] == state.get("history_cursor")), None)
                        if selected:
                            group_key = selected.get("group_key") or selected.get("group", {}).get("key")
                            if group_key:
                                if key == curses.KEY_LEFT:
                                    state["history_expanded"].discard(group_key)
                                    if selected["kind"] == "run" and selected.get("grouped"):
                                        state["history_cursor"] = ("group", group_key)
                                else:
                                    state["history_expanded"].add(group_key)
                elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
                    if state["run_focus"]:
                        delta = {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                                 curses.KEY_PPAGE: -5, curses.KEY_NPAGE: 5}[key]
                        state["run_offset"] = max(0, state["run_offset"] + delta)
                    else:
                        _sorted, items = normalize_history_state(state)
                        if items:
                            keys = [item["key"] for item in items]
                            index = keys.index(state["history_cursor"])
                            delta = {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                                     curses.KEY_PPAGE: -5, curses.KEY_NPAGE: 5}[key]
                            state["history_cursor"] = keys[max(0, min(len(keys) - 1, index + delta))]
                elif key in (curses.KEY_HOME, curses.KEY_END):
                    if state["run_focus"]:
                        target = "run_offset"
                        if key == curses.KEY_HOME:
                            state[target] = 0
                        else:
                            state[target] = max(0, len(state["runs"]) - 1)
                    else:
                        _sorted, items = normalize_history_state(state)
                        if items:
                            state["history_cursor"] = items[0 if key == curses.KEY_HOME else -1]["key"]
        return 0

    result = None
    try:
        result = curses.wrapper(session)
    finally:
        stop.set()
        request_refresh()
        worker.join(timeout=0.2)
        ollama_worker.join(timeout=0.2)
        with lock:
            rapl_reader = state.get("rapl_reader")
        if rapl_reader is not None:
            rapl_reader.stop()
        if result != "bench" or owns_collector:
            collector.stop()
    if result == "reload":
        os.execv(sys.executable, [sys.executable, *sys.argv])
    return result
