"""Lokale Weboberfläche für llmtop: Monitor, Run-History, Benchmark und Ollama-Verwaltung.

Der Server nutzt ausschließlich die Standardbibliothek (`http.server`). Er liest
dieselben Quellen wie TUI und `--once` und startet Benchmarks über denselben
`BenchRunner` wie die Bench-Ansicht. Die Oberfläche ist als eine Seite mit
eingebettetem CSS und JavaScript in diesem Modul enthalten, damit keine weiteren
Dateien gepflegt oder ausgeliefert werden müssen.

Schutz: Standardmäßig nur Loopback. Der Host-Header wird gegen die erlaubten
Namen geprüft (DNS-Rebinding), schreibende Endpunkte verlangen das zufällige
Sitzungstoken aus der ausgelieferten Seite (CSRF).
"""
import hashlib
import ipaddress
import json
import logging
import secrets
import socket
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler

import llmtop_bench
import llmtop_metrics
import llmtop_sources
import llmtop_strata

log = logging.getLogger(__name__)

DEFAULT_WEB_BIND = "127.0.0.1"
DEFAULT_WEB_PORT = 11436
SENSOR_INTERVAL = 1.0
OLLAMA_INTERVAL = 2.0
SPARK_POINTS = 120
MAX_BODY = 16 * 1024
MAX_BENCH_LOG = 400
HISTORY_LIMIT = 2000
RUN_TRACK_POINTS = 1800   # 30 Minuten bei 1 s
RUN_SEND_POINTS = 300


def _json_copy(value):
    """Tiefe, JSON-sichere Kopie (auch für Werte aus anderen Threads)."""
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


# ---------------------------------------------------------------- Sensoren --

class LiveSampler:
    """Erfasst Sensoren und Ollama-Status in zwei Hintergrundthreads.

    Wie in der TUI läuft Ollama in einem eigenen Thread, damit ein langsamer
    Server die Sensorwerte nicht verzögert. Die letzten Werte stehen zusätzlich
    als kurze Zeitreihe für die Verlaufslinien bereit.
    """

    def __init__(self, host, use_nvidia=True, interval=SENSOR_INTERVAL):
        self.host = host
        self.use_nvidia = use_nvidia
        self.interval = max(0.2, float(interval))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads = []
        self.series = {key: deque(maxlen=SPARK_POINTS) for key in
                       ("t", "cpu", "ram", "cpu_w", "cpu_t", "gpu", "vram", "gpu_w", "gpu_t")}
        self.state = {"sensors": None, "ollama": {"ok": False, "version": None, "models": [],
                                                   "error": "Messung"},
                      "strata": {"ok": False, "available": False, "models": [], "error": None},
                      "runs": [], "updated": None}
        self.tracker = RunTracker()

    def start(self):
        for name, target in (("llmtop-web-sensors", self._sensor_loop),
                             ("llmtop-web-ollama", self._ollama_loop),
                             ("llmtop-web-strata", self._strata_loop)):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def stop(self):
        self._stop.set()

    def _ollama_loop(self):
        while not self._stop.is_set():
            result = llmtop_sources.collect_ollama(self.host)
            with self._lock:
                self.state["ollama"] = result
            self._stop.wait(OLLAMA_INTERVAL)

    def _strata_loop(self):
        while not self._stop.is_set():
            result = llmtop_strata.collect_strata()
            with self._lock:
                self.state["strata"] = result
            if not result["available"]:
                return  # kein strata-CLI: nicht erneut suchen
            self._stop.wait(max(OLLAMA_INTERVAL, self.interval))

    def sample_sensors(self, previous):
        """Ein Sensordurchlauf; liefert (Messwerte, neue CPU-Summen)."""
        current = llmtop_sources.read_cpu_totals()
        cpu = llmtop_sources.cpu_percent(previous, current) if previous else None
        gpus, gpu_error = llmtop_sources.collect_gpus(self.use_nvidia)
        power = llmtop_sources.collect_cpu_power(gpus=gpus)
        temp, temp_source = llmtop_sources.cpu_temperature()
        ram_pct, ram_total, ram_avail = llmtop_sources.get_ram_pct()
        sensors = {
            "cpu": {"pct": cpu, "name": llmtop_sources.cpu_name(),
                    "cores": llmtop_sources.cpu_count(), "temp_c": temp,
                    "temp_source": temp_source, "power_w": power.get("watt"),
                    "power_limit_w": power.get("limit"), "power_source": power.get("source")},
            "ram": {"pct": ram_pct, "total_gib": ram_total, "avail_gib": ram_avail},
            "gpus": gpus, "gpu_error": gpu_error,
        }
        return sensors, current

    def _sensor_loop(self):
        previous = llmtop_sources.read_cpu_totals()
        while not self._stop.wait(self.interval):
            try:
                sensors, previous = self.sample_sensors(previous)
                runs = _display_runs()
            except Exception as exc:  # Sensorfehler dürfen den Server nie beenden
                log.debug("Web-Sampler: %s", exc, exc_info=True)
                continue
            self._record(sensors, runs)

    def _record(self, sensors, runs):
        gpus = sensors.get("gpus") or []
        utils = [g["util"] for g in gpus if isinstance(g.get("util"), (int, float))]
        vram = _vram_values(gpus)
        watts = [g["power_watt"] for g in gpus if isinstance(g.get("power_watt"), (int, float))
                 and g.get("power_scope") != "cpu"]
        temps = [g["temp_c"] for g in gpus if isinstance(g.get("temp_c"), (int, float))]
        with self._lock:
            self.tracker.update(runs, sensors, time.time())
            self.state.update(sensors=sensors, runs=runs, updated=time.time())
            point = {"t": round(time.time(), 1), "cpu": sensors["cpu"]["pct"],
                     "ram": sensors["ram"]["pct"], "cpu_w": sensors["cpu"]["power_w"],
                     "gpu": max(utils) if utils else None, "vram": max(vram) if vram else None,
                     "gpu_w": sum(watts) if watts else None,
                     "cpu_t": sensors["cpu"]["temp_c"], "gpu_t": max(temps) if temps else None}
            for key, value in point.items():
                self.series[key].append(None if value is None else round(float(value), 2))

    def snapshot(self):
        with self._lock:
            state = _json_copy(self.state)
            state["series"] = {key: list(values) for key, values in self.series.items()}
            state["run_series"] = self.tracker.export()
        return state


def _vram_values(gpus):
    """VRAM-Anteile für Verläufe; feste iGPU-Bereiche zählen nur ohne eigene Grafikkarte."""
    return [g["vram_pct"] for g in llmtop_sources.compute_gpus(gpus) if isinstance(g.get("vram_pct"), (int, float))]


def _sensor_totals(sensors):
    """Verdichtet GPU- und CPU-Werte eines Sensordurchlaufs für die Run-Verläufe."""
    gpus = sensors.get("gpus") or []
    utils = [g["util"] for g in gpus if isinstance(g.get("util"), (int, float))]
    vram = _vram_values(gpus)
    gpu_w = [g["power_watt"] for g in gpus if isinstance(g.get("power_watt"), (int, float))
             and g.get("power_scope") != "cpu"]
    cpu = sensors.get("cpu") or {}
    return {"gpu": max(utils) if utils else None, "vram": max(vram) if vram else None,
            "gpu_w": sum(gpu_w) if gpu_w else None, "cpu_w": cpu.get("power_w"),
            "cpu": cpu.get("pct")}


class RunTracker:
    """Zeitreihen je aktivem Run (Laufzeit, gemeldete Tokens, Hardware, Energie).

    Nur solange ein Run in der Live-Datei steht; danach verschwindet die Reihe.
    Tokens stammen ausschließlich aus den Meldungen der Quelle (Adapter melden sie
    teils live, direkte Runs erst am Ende); es wird nichts geschätzt.
    """

    def __init__(self, maxlen=RUN_TRACK_POINTS):
        self.maxlen = maxlen
        self.tracks = {}

    @staticmethod
    def key(run):
        return f"{run.get('source')}|{run.get('run_id')}"

    def update(self, runs, sensors, now):
        seen = set()
        totals = _sensor_totals(sensors)
        for run in runs or []:
            key = self.key(run)
            seen.add(key)
            started = llmtop_metrics._parse_time(run.get("started_at"))
            elapsed = max(0.0, now - started.timestamp()) if started else None
            track = self.tracks.setdefault(key, {"points": deque(maxlen=self.maxlen),
                                                 "energy_wh": 0.0, "last": None})
            if run.get("status") != "running" and track["points"]:
                # Abgeschlossen: Reihe einfrieren, keine Hardwarewerte nach dem Ende.
                continue
            t = elapsed if elapsed is not None else (track["points"][-1]["t"] + 1 if track["points"] else 0.0)
            watts = sum(v for v in (totals["gpu_w"], totals["cpu_w"]) if isinstance(v, (int, float)))
            if track["last"] is not None and watts:
                track["energy_wh"] += watts * max(0.0, now - track["last"]) / 3600.0
            track["last"] = now
            out = run.get("output_tokens") if isinstance(run.get("output_tokens"), (int, float)) else None
            rate = None
            previous = next((p for p in reversed(track["points"]) if p["out"] is not None), None)
            if out is not None and previous is not None and t - previous["t"] > 0 and out >= previous["out"]:
                # Rate über das letzte Fenster mit Tokenzuwachs (geglättet über ≥ 2 s).
                base = next((p for p in reversed(track["points"]) if p["out"] is not None
                             and t - p["t"] >= 2.0), previous)
                if t - base["t"] > 0:
                    rate = (out - base["out"]) / (t - base["t"])
            track["points"].append({
                "t": round(t, 1), "out": out, "rate": None if rate is None else round(rate, 2),
                "ctx": run.get("context_tokens") if isinstance(run.get("context_tokens"), (int, float)) else None,
                "gpu": totals["gpu"], "vram": totals["vram"], "cpu": totals["cpu"],
                "gpu_w": totals["gpu_w"], "cpu_w": totals["cpu_w"],
                "wh": round(track["energy_wh"], 5)})
        for key in list(self.tracks):
            if key not in seen:
                del self.tracks[key]

    def export(self, limit=RUN_SEND_POINTS):
        result = {}
        for key, track in self.tracks.items():
            points = list(track["points"])
            if len(points) > limit:
                step = len(points) / limit
                points = [points[int(i * step)] for i in range(limit - 1)] + [points[-1]]
            result[key] = {"points": points, "energy_wh": round(track["energy_wh"], 5)}
        return result


def _display_runs():
    from llmtop_tui import current_display_runs
    return current_display_runs(llmtop_metrics.load_run_events())


# ---------------------------------------------------------------- Run-Daten --

def enrich_run(run, models=()):
    """Ergänzt einen Run um abgeleitete Kennzahlen für die Weboberfläche."""
    item = dict(run)
    model = llmtop_metrics.model_for_run(run, list(models))
    used, limit, pct = llmtop_metrics.context_values(run, model)
    energy = llmtop_metrics.energy_metrics(run)
    item.update({
        "source_label": llmtop_metrics.run_source_label(run),
        "identity": llmtop_metrics.run_identity_label(run),
        "total_tokens": llmtop_metrics.total_tokens(run),
        "rate": llmtop_metrics.token_rate(run),
        "prefill_rate": llmtop_metrics.prefill_rate(run),
        "context_used": used, "context_limit": limit, "context_pct": pct,
        "energy_j": energy.get("energy_j"),
        "j_per_1k_out": energy.get("joule_per_1000_output_tokens"),
        "track_key": RunTracker.key(run),
    })
    return item


def run_history(limit=HISTORY_LIMIT, models=()):
    runs = llmtop_metrics.load_run_history(limit=limit)
    runs.sort(key=lambda r: r.get("finished_at") or "", reverse=True)
    return [enrich_run(run, models) for run in runs]


def _group_id(key):
    source, (field, value) = key
    return f"{source}|{field}|{value}"


def history_groups(runs, models=()):
    """Gruppiert Runs wie die TUI (Chat-, Session- bzw. Lineage-ID je Quelle).

    Nutzt dieselben Funktionen wie die History der Haupt-TUI; die Gruppenzeile
    trägt die Werte des neuesten Runs sowie Summen für Dauer, Energie und
    Kompaktierungen. Einzelruns ohne gruppierbare Kennung bleiben ungruppiert.
    """
    from llmtop_tui import build_history_groups
    raw = {(r.get("source"), r.get("run_id")): r for r in runs}
    result = []
    for group in build_history_groups(list(raw.values()), "zeit", True):
        aggregate = enrich_run(group["aggregate"], models)
        aggregate["model"] = group["aggregate"].get("model")
        aggregate["source_label"] = group["aggregate"].get("_source_label") or aggregate["source_label"]
        aggregate.pop("_source_label", None)
        aggregate["base_model"] = group["runs"][0].get("model") if group["runs"] else None
        members = sorted(group["runs"], key=lambda r: r.get("finished_at") or "", reverse=True)
        tokens = [r.get("total_tokens") for r in members]
        aggregate["group_tokens"] = (sum(t for t in tokens if isinstance(t, (int, float)))
                                     if any(isinstance(t, (int, float)) for t in tokens) else None)
        result.append({"id": _group_id(group["key"]), "grouped": bool(group["grouped"]),
                       "field": group["key"][1][0], "count": len(members),
                       "aggregate": aggregate, "runs": members})
    return result


# ---------------------------------------------------------------- Benchmark --

def judge_sources_view():
    """CLI-Judge-Quellen für die Seite, frisch geprüft und ohne die interne Optionsliste."""
    return [{key: value for key, value in source.items() if key != "flags"}
            for source in llmtop_bench.judge_sources(refresh=True)]


def session_summary(session):
    """Kurzeintrag einer Sitzung für die Liste."""
    models = [m for m in session.get("models", []) if isinstance(m, dict)]
    best = llmtop_bench.best_model(session)
    suite = session.get("suite") or {}
    return {"bench_id": session.get("bench_id"), "started_at": session.get("started_at"),
            "finished_at": session.get("finished_at"), "status": session.get("status"),
            "profile": suite.get("profile"), "suite_id": suite.get("id"),
            "task_count": len(suite.get("tasks") or []), "model_count": len(models),
            "models": [m.get("model") for m in models],
            "best_model": best[1] if best else None, "best_quality": best[0] if best else None,
            "judge": (session.get("judge") or {}).get("model"),
            "judge_label": (session.get("judge") or {}).get("label")
            or llmtop_bench.judge_label((session.get("judge") or {}).get("model")) or None,
            "judge_external": bool((session.get("judge") or {}).get("external")),
            "judge_rated": (session.get("judge") or {}).get("rated"),
            "judge_total": (session.get("judge") or {}).get("total"),
            "custom_settings": _custom_settings(session.get("options") or {}),
            "settings": _settings_view(session.get("options") or {}),
            "changed_settings": _changed_settings(session.get("options") or {}),
            "repeat": (session.get("options") or {}).get("repeat") or 1,
            "duration_s": _duration(session.get("started_at"), session.get("finished_at")),
            "warnings": len(session.get("warnings") or []),
            "gpus": (session.get("hardware") or {}).get("gpus") or [],
            "results": _model_results(models)}


def _duration(start, end):
    a, b = llmtop_metrics._parse_time(start), llmtop_metrics._parse_time(end)
    return round((b - a).total_seconds(), 1) if a and b and b >= a else None


def _settings_view(stored):
    keys = list(llmtop_bench.PARAM_LIMITS) + ["num_predict", "keep_alive", "think"]
    return {k: stored.get(k) for k in keys if stored.get(k) not in (None, "")}


def _changed_settings(stored):
    """Von den Standardwerten abweichende Parameter; entfernte Werte als None (Modellwert)."""
    if "keep_alive" not in stored:
        return {}
    defaults = dict(llmtop_bench.OPTIONS, keep_alive=llmtop_bench.KEEP_ALIVE, num_predict=None)
    keys = list(llmtop_bench.PARAM_LIMITS) + ["num_predict", "keep_alive", "think"]
    return {k: stored.get(k) for k in keys if stored.get(k) != defaults.get(k)}


def _model_results(models):
    """Kompakte Ergebnisse je Modell für die Sitzungsliste, beste Qualität zuerst."""
    rows = []
    for m in models:
        summary = m.get("summary") or {}
        rows.append({"model": m.get("model"), "backend": m.get("backend") or "ollama",
                     "status": m.get("status"), "partial": llmtop_bench.is_partial(m),
                     "planned": m.get("tasks_planned"),
                     "quality": summary.get("quality"), "judge": summary.get("judge"),
                     "tps": summary.get("decode_tps_med"), "ttft": summary.get("ttft_med_s"),
                     "energy_wh": summary.get("energy_wh"), "wall_s": summary.get("wall_s"),
                     "tasks": summary.get("tasks_run"), "params": m.get("params"), "quant": m.get("quant")})
    return sorted(rows, key=lambda x: (x["quality"] is None, x["partial"], -(x["quality"] or 0)))


def _custom_settings(stored):
    """True, wenn eine Sitzung mit abweichenden Modellparametern lief."""
    defaults = dict(llmtop_bench.OPTIONS, keep_alive=llmtop_bench.KEEP_ALIVE, num_predict=None)
    keys = set(llmtop_bench.PARAM_LIMITS) | {"keep_alive", "num_predict", "think"}
    if "keep_alive" not in stored:
        return False  # Sitzungen vor 2.5.7 liefen immer mit den Standardwerten
    return any(stored.get(k) != defaults.get(k) for k in keys)


def session_detail(session, sessions):
    """Vollständige Sitzung plus Vergleich mit der vorherigen gleicher Suite."""
    previous = llmtop_bench.find_previous(sessions, session)
    tasks = {t["id"]: {"id": t["id"], "category": t["category"], "judge": bool(t.get("judge"))}
             for t in llmtop_bench.ALL_TASKS}
    return {"session": session,
            "previous": session_summary(previous) if previous else None,
            "deltas": llmtop_bench.compare_deltas(session, previous),
            "catalog": tasks, "ceiling": llmtop_bench.result_note(session)}


class WebBench:
    """Hält höchstens einen laufenden Benchmark des Webservers und seinen Fortschritt."""

    def __init__(self, host, use_nvidia=True, rapl_reader=None, store_path=None,
                 baseline_s=None, runner_factory=None):
        self.host = host
        self.use_nvidia = use_nvidia
        self.rapl_reader = rapl_reader
        self.store_path = store_path
        self.baseline_s = llmtop_bench.BASELINE_SECONDS if baseline_s is None else baseline_s
        self.runner_factory = runner_factory or llmtop_bench.BenchRunner
        self._lock = threading.Lock()
        self.runner = None
        self.thread = None
        self.cancel = None
        self.state = self._idle()

    @staticmethod
    def _idle():
        return {"running": False, "phase": "idle", "progress": {}, "log": [], "session": None,
                "started": None, "estimate_s": None, "config": None, "error": None,
                "judge": None, "bench_id": None, "models_done": 0,
                "tasks_done": 0, "tasks_total": None, "per_model": None, "_model_tasks": 0,
                "model_stats": {}}

    def _engine(self, name=None):
        """Backend der Anfrage: Ollama (Standard) oder Strata (Adresse und Key aus Umgebung/.env)."""
        name = name or "ollama"
        return llmtop_bench.make_backend(name, None if name == "strata" else self.host)

    @staticmethod
    def split_key(key):
        """Auswahlschlüssel -> (Backend, Modellname): `strata::NAME` ist Strata, alles andere Ollama."""
        key = str(key)
        return ("strata", key[len(STRATA_PREFIX):]) if key.startswith(STRATA_PREFIX) else ("ollama", key)

    def _scan(self, engine):
        """Modelle eines Backends samt Details; jeder Eintrag trägt `backend` und `key`."""
        strata = engine.name == "strata"
        installed = llmtop_bench.scan_models(self.host, self.use_nvidia, engine if strata else None)
        tags = {t["name"]: t for t in engine.list_models()}
        names = [m["model"] for m in installed if m["model"] in tags]
        with ThreadPoolExecutor(max_workers=4) as pool:
            details = dict(zip(names, pool.map(lambda n: engine.model_info(tags[n]), names)))
        for entry in installed:
            info = details.get(entry["model"]) or {}
            entry.update(context_length=info.get("context_length"),
                         capabilities=info.get("capabilities"), family=info.get("family"),
                         digest=info.get("digest"), backend=engine.name,
                         key=(STRATA_PREFIX if strata else "") + entry["model"])
            if strata:
                item = (tags.get(entry["model"]) or {}).get("_strata") or {}
                entry["quant"] = entry["quant"] or item.get("model") or ""
                entry["hint"] = ("läuft gerade" if item.get("running") else
                                 "wird beim Lauf gestartet (Modellwechsel dauert Minuten)"
                                 if item.get("display") else "läuft nur, solange der Start besteht")
        return installed

    def options(self):
        """Modelle beider Quellen (Ollama, Strata), Kategorien und Profile für das Formular."""
        ollama = self._engine("ollama")
        strata = self._engine("strata")
        with ThreadPoolExecutor(max_workers=2) as pool:
            ollama_models, strata_models = pool.map(self._scan, (ollama, strata))
        installed = ollama_models + strata_models
        sessions = llmtop_bench.load_sessions(self.store_path)
        profiles = {}
        for profile in llmtop_bench.PROFILES:
            tasks = llmtop_bench.select_tasks(profile)
            profiles[profile] = {"tasks": len(tasks),
                                 # Kontext, den Langkontext-Aufgaben unabhängig vom eingestellten num_ctx belegen
                                 "long_context": max([t.get("num_ctx") or 0 for t in tasks] or [0]),
                                 "per_category": {c: sum(1 for t in tasks if t["category"] == c)
                                                  for c in llmtop_bench.CATEGORIES}}
        walls = [t["metrics"]["wall_s"] for s in sessions for m in s.get("models", [])
                 for t in m.get("tasks", []) if (t.get("metrics") or {}).get("wall_s")]
        per_task = (sorted(walls)[len(walls) // 2] if walls
                    else llmtop_bench.DEFAULT_SECONDS_PER_TASK)
        notice = None
        if not strata_models:
            if strata.server_name and strata.server_ready is False:
                notice = f"Strata lädt noch das Modell ({strata.server_name}); danach „neu einlesen“."
            elif not strata.api_key:
                notice = ("Kein Strata-Key: weder LLMTOP_STRATA_KEY gesetzt noch ein laufendes "
                          "`strata launch` gefunden.")
            else:
                notice = f"Strata ({strata.host}) nicht erreichbar oder Key abgelehnt."
        # Ollama-Judges bewerten über den Ollama-Host, nicht über Strata.
        return {"backends": {"ollama": {"count": len(ollama_models), "notice": None},
                             "strata": {"count": len(strata_models), "notice": notice,
                                        "key_source": strata.key_source,
                                        "server": strata.server_name}},
                "judge_models": [{"model": m["model"]} for m in ollama_models],
                "models": installed, "judges": judge_sources_view(), "answer_limit": llmtop_bench.ANSWER_LIMIT,
                "categories": llmtop_bench.CATEGORIES, "profiles": profiles,
                "seconds_per_task": per_task,
                "seconds_per_model": llmtop_bench.SECONDS_PER_MODEL_OVERHEAD,
                "baseline_s": self.baseline_s, "vram_mb": llmtop_bench._total_vram_mb(self.use_nvidia),
                "defaults": {"options": dict(llmtop_bench.OPTIONS), "keep_alive": llmtop_bench.KEEP_ALIVE},
                "limits": {k: [low, high, kind.__name__]
                           for k, (kind, low, high) in llmtop_bench.PARAM_LIMITS.items()},
                "num_predict_limits": list(llmtop_bench.NUM_PREDICT_LIMITS),
                "presets": llmtop_bench.PRESETS,
                "task_num_predict": sorted({t["num_predict"] for t in llmtop_bench.ALL_TASKS})}

    def validate(self, config):
        """Prüft eine Startanfrage und liefert (Modelle, Aufgaben, normierte Konfiguration)."""
        if not isinstance(config, dict):
            raise ValueError("Ungültige Anfrage")
        profile = config.get("profile") or "quick"
        categories = config.get("categories")
        if categories is not None and not isinstance(categories, list):
            raise ValueError("Kategorien müssen eine Liste sein")
        tasks = llmtop_bench.select_tasks(profile, categories)
        if not tasks:
            raise ValueError("Keine Aufgaben für die gewählten Kategorien")
        wanted = config.get("models")
        if wanted is not None and not isinstance(wanted, list):
            raise ValueError("Modelle müssen als Liste angegeben werden")
        if not wanted:
            raise ValueError("Mindestens ein Modell auswählen")
        # Schlüssel: `name` (Ollama) oder `strata::name`; je Backend wird nur abgefragt, was gebraucht wird.
        picked = {"ollama": [], "strata": []}
        for key in wanted:
            backend, name = self.split_key(key)
            picked[backend].append(name)
        tags = {}
        for backend, names in picked.items():
            if not names:
                continue
            tags[backend] = self._engine(backend).list_models()
            if not tags[backend]:
                raise ValueError("Keine Modelle installiert oder Server nicht erreichbar"
                                 + (" (Strata: läuft `strata launch`? sonst LLMTOP_STRATA_KEY setzen)"
                                    if backend == "strata" else ""))
            known = [m["name"] for m in tags[backend]]
            unknown = [n for n in names if n not in known]
            if unknown:
                raise ValueError("Unbekannte Modelle: " + ", ".join(
                    (STRATA_PREFIX if backend == "strata" else "") + n for n in unknown))
        embedding = [m["name"] for m in tags.get("ollama", [])
                     if m["name"] in picked["ollama"] and isinstance(m.get("capabilities"), list)
                     and "completion" not in m["capabilities"] and "embedding" in m["capabilities"]]
        if embedding:
            raise ValueError("Reine Embedding-Modelle sind nicht testbar: " + ", ".join(embedding))
        # Reihenfolge: erst Ollama, dann Strata, jeweils wie in der Modellliste.
        targets = [(backend, m["name"]) for backend in ("ollama", "strata")
                   for m in tags.get(backend, []) if m["name"] in picked[backend]]
        models = [name for _backend, name in targets]
        installed = [m["name"] for m in llmtop_bench.list_models(self.host)]
        try:
            repeat = int(config.get("repeat") or 1)
            cooldown = float(config.get("cooldown") or 0.0)
        except (TypeError, ValueError):
            raise ValueError("Wiederholungen und Pause müssen Zahlen sein") from None
        if not 1 <= repeat <= 10:
            raise ValueError("Wiederholungen müssen zwischen 1 und 10 liegen")
        if not 0 <= cooldown <= 3600:
            raise ValueError("Pause muss zwischen 0 und 3600 Sekunden liegen")
        settings = config.get("settings") or {}
        if not isinstance(settings, dict):
            raise ValueError("Modellparameter müssen ein Objekt sein")
        options, keep_alive, num_predict, think = llmtop_bench.run_settings(settings)
        judge = config.get("judge") or None
        if judge is not None:
            if not isinstance(judge, str):
                raise ValueError("Judge muss ein Text sein")
            judge = llmtop_bench.resolve_judge(judge, installed, refresh=True)
        used = {backend for backend, _name in targets}
        normalized = {"backend": used.pop() if len(used) == 1 else "mixed", "targets": targets,
                      "models": models, "profile": profile,
                      "categories": categories or list(llmtop_bench.CATEGORIES),
                      "repeat": repeat, "cooldown": cooldown,
                      "execute": bool(config.get("execute", True)), "judge": judge,
                      "judge_label": llmtop_bench.judge_label(judge) if judge else None,
                      "judge_external": bool(judge) and llmtop_bench.split_judge_spec(judge)[0] is not None,
                      "settings": dict(options, keep_alive=keep_alive, num_predict=num_predict,
                                       think=think)}
        return targets, tasks, normalized

    def start(self, config):
        models, tasks, normalized = self.validate(config)
        with self._lock:
            if self.state["running"]:
                raise RuntimeError("Es läuft bereits ein Benchmark")
            self.cancel = None
            self.state = dict(self._idle(), running=True, phase="start")  # Platz sofort belegen
        try:
            self._launch(config, models, tasks, normalized)
        except Exception:
            with self._lock:  # Aufbau gescheitert: der nächste Start muss möglich bleiben
                self.state = self._idle()
            raise
        return normalized

    def _launch(self, config, models, tasks, normalized):
        """Baut den Runner außerhalb der Sperre auf (Strata-Aufrufe dauern) und startet ihn."""
        sessions = llmtop_bench.load_sessions(self.store_path)
        backends = {"ollama": self._engine("ollama"), "strata": self._engine("strata")}
        with self._lock:
            self.cancel = threading.Event()
            per_model = len(tasks) * normalized["repeat"]
            self.state.update(running=True, phase="start", started=time.time(),
                              config=normalized, per_model=per_model,
                              tasks_total=per_model * len(models),
                              estimate_s=llmtop_bench.estimate_seconds(
                                  tasks, normalized["repeat"], len(models), sessions))
            self.runner = self.runner_factory(
                self.host, models, tasks, repeat=normalized["repeat"],
                use_nvidia=self.use_nvidia, rapl_reader=self.rapl_reader,
                execute=normalized["execute"], cooldown=normalized["cooldown"],
                baseline_s=self.baseline_s, cancel_event=self.cancel, on_event=self._on_event,
                store_path=self.store_path, profile=normalized["profile"],
                judge_model=normalized["judge"], settings=config.get("settings") or {},
                backends=backends,
                judge_host=self.host)
            self.thread = threading.Thread(target=self._run, name="llmtop-web-bench", daemon=True)
            self.thread.start()

    def _run(self):
        try:
            self.runner.run()
        except Exception as exc:
            log.warning("Web-Benchmark fehlgeschlagen: %s", exc, exc_info=True)
            with self._lock:
                self.state["error"] = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            with self._lock:
                self.state["running"] = False
                self.state["phase"] = "done"

    def _on_event(self, event):
        # Läuft im Runner-Thread; Kopien entstehen dort, wo die Sitzung verändert wird.
        kind = event.get("type")
        with self._lock:
            state = self.state
            if kind == "start":
                state["session"] = _json_copy(event["session"])
                state["bench_id"] = event["session"].get("bench_id")
                state["phase"] = "baseline"
            elif kind == "model_start":
                state["phase"] = "model"
                state["progress"] = {"model": event.get("model"), "task_id": "Kaltstart",
                                     "number": 0, "total": None}
            elif kind == "model_loading":
                state["progress"] = dict(state["progress"], task_id="Modell wird geladen")
            elif kind == "restore":
                state["phase"] = "restore"
                state["progress"] = {"model": event.get("label") or "Strata",
                                     "task_id": "vorherigen Zustand wiederherstellen", "number": 0, "total": None}
            elif kind == "task_start":
                state["phase"] = "task"
                state["progress"] = {key: event.get(key) for key in
                                     ("model", "task_id", "category", "rep", "number", "total")}
            elif kind == "task_done":
                entry = event.get("entry") or {}
                metrics = entry.get("metrics") or {}
                state["_model_tasks"] += 1
                state["tasks_done"] += 1
                stats = state["model_stats"].setdefault(event.get("model"), {})
                stats["done"] = stats.get("done", 0) + 1
                if isinstance(entry.get("score"), (int, float)):
                    stats["score_sum"] = stats.get("score_sum", 0.0) + entry["score"]
                    stats["scored"] = stats.get("scored", 0) + 1
                if isinstance(metrics.get("decode_tps"), (int, float)) and metrics["decode_tps"] > 0:
                    stats["tps_sum"] = stats.get("tps_sum", 0.0) + metrics["decode_tps"]
                    stats["tps_n"] = stats.get("tps_n", 0) + 1
                for key, value in (("wall_s", metrics.get("wall_s")), ("energy_j", metrics.get("energy_j")),
                                   ("ttft_s", metrics.get("first_token_duration_s")
                                    if llmtop_bench.timing_valid(entry) else None)):
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                        stats[key + "_sum"] = stats.get(key + "_sum", 0.0) + value
                        stats[key + "_n"] = stats.get(key + "_n", 0) + 1
                if entry.get("error"):
                    stats["errors"] = stats.get("errors", 0) + 1
                state["log"].append({
                    "model": event.get("model"), "task_id": entry.get("task_id"),
                    "category": entry.get("category"), "rep": entry.get("rep"),
                    "score": entry.get("score"), "check": entry.get("check"),
                    "error": entry.get("error"), "truncated": entry.get("truncated"),
                    "wall_s": metrics.get("wall_s"), "decode_tps": metrics.get("decode_tps"),
                    "output_tokens": metrics.get("output_tokens"),
                    "ttft_s": metrics.get("first_token_duration_s")})
                del state["log"][:-MAX_BENCH_LOG]
            elif kind == "model_done":
                state["models_done"] += 1
                # Übersprungene Aufgaben (Abbruch nach Fehlern) zählen als erledigt.
                if state["per_model"]:
                    state["tasks_done"] = state["models_done"] * state["per_model"]
                state["_model_tasks"] = 0
                if self.runner is not None and self.runner.session is not None:
                    state["session"] = _json_copy(self.runner.session)
            elif kind == "judge_start":
                state["phase"] = "judge"
                state["judge"] = {"model": event.get("model"), "label": event.get("label") or event.get("model"),
                                  "external": bool(event.get("external")), "rated": 0, "failed": 0}
                state["progress"] = dict(state["progress"], task_id="Judge-Bewertung")
            elif kind == "judge_done":
                if state["judge"] is not None:
                    state["judge"]["failed" if event.get("error") else "rated"] += 1
            elif kind == "done":
                state["session"] = _json_copy(event["session"])
                state["phase"] = "done"

    def request_cancel(self):
        with self._lock:
            if not self.state["running"] or self.cancel is None:
                return False
            self.cancel.set()
            self.state["phase"] = "cancelling"
            return True

    def snapshot(self):
        """Zustand für die Seite; ohne die vollständige Sitzung (die lädt die Ergebnisansicht)."""
        with self._lock:
            session = self.state.get("session") or {}
            light = {k: v for k, v in self.state.items() if k != "session" and not k.startswith("_")}
            state = _json_copy(light)
            state["session_status"] = session.get("status")
        if state["started"]:
            state["elapsed_s"] = round(time.time() - state["started"], 1)
        return state


# --------------------------------------------------------- Ollama-Verwaltung --
# Modelle herunterladen, löschen, kopieren, als Variante mit eigenen Parametern
# anlegen, laden und entladen; Serverkonfiguration nur lesend (Ollama bietet
# dafür keine API, das Snippet zum Ändern erzeugt die Seite).

ADMIN_PARAMS = {  # Parameter für Modellvarianten: (Typ, Minimum, Maximum)
    "num_ctx": (int, 256, 1048576), "num_predict": (int, -2, 1048576),
    "temperature": (float, 0.0, 2.0), "top_p": (float, 0.0, 1.0), "top_k": (int, 1, 1000),
    "min_p": (float, 0.0, 1.0), "repeat_penalty": (float, 0.5, 2.0), "seed": (int, -1, 2**31 - 1),
    "num_gpu": (int, -1, 1000), "num_thread": (int, 1, 1024),
}
MAX_PULL_JOBS = 20
MAX_SYSTEM_PROMPT = 4000
_SHOW_LIMITS = {"modelfile": 12000, "template": 4000, "license": 3000, "system": 4000, "parameters": 4000}


def _meta_value(value):
    """Kürzt Array-Metadaten (z. B. head_count_kv je Schicht) auf eine Zusammenfassung."""
    if not isinstance(value, list):
        return value
    numbers = [v for v in value if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not value:
        return "[]"
    if len(numbers) == len(value):
        low, high = min(numbers), max(numbers)
        return f"{low} (×{len(value)})" if low == high else f"{low}–{high} ({len(value)} Werte)"
    return f"{len(value)} Werte"


def _clip(text, limit):
    text = text if isinstance(text, str) else ""
    return text if len(text) <= limit else text[:limit] + f"\n… ({len(text) - limit} Zeichen gekürzt)"


class OllamaAdmin:
    """Verwaltung des Ollama-Servers für die Weboberfläche (alles über die Ollama-API)."""

    def __init__(self, host, busy=None):
        self.host = host
        self.busy = busy or (lambda: False)   # True, solange ein Benchmark läuft
        self.lock = threading.Lock()
        self.pulls = {}                       # Modell -> Downloadzustand
        self.updating = False                 # „Alle aktualisieren“ läuft
        self._config_cache = (0.0, None)

    @staticmethod
    def _name(value, field="model"):
        if not isinstance(value, str):
            raise ValueError(f"{field}: Modellname als Text erwartet")
        name = value.strip()
        if not llmtop_sources.valid_model_name(name):
            raise ValueError(f"{field}: ungültiger Modellname")
        return name

    def _guard_bench(self, action):
        if self.busy():
            raise RuntimeError(f"{action} ist während eines Benchmarks gesperrt")

    def models(self):
        tags = llmtop_sources.http_json(self.host, "/api/tags", timeout=5.0).get("models") or []
        try:
            loaded = llmtop_sources.correct_ollama_memory(
                self.host, llmtop_sources.http_json(self.host, "/api/ps", timeout=3.0).get("models") or [])
        except Exception:
            loaded = []
        ps = {m.get("name"): m for m in loaded if isinstance(m, dict)}
        result = []
        for tag in tags:
            if not isinstance(tag, dict) or not isinstance(tag.get("name"), str):
                continue
            details = tag.get("details") if isinstance(tag.get("details"), dict) else {}
            run = ps.get(tag["name"])
            size = run.get("size") if run else None
            result.append({
                "name": tag["name"], "size": tag.get("size"), "modified_at": tag.get("modified_at"),
                "digest": str(tag.get("digest") or "")[:12] or None,
                "family": details.get("family"), "params": details.get("parameter_size"),
                "quant": details.get("quantization_level"), "format": details.get("format"),
                "context_length": details.get("context_length"),
                "parent": details.get("parent_model") or None,
                "capabilities": tag.get("capabilities") if isinstance(tag.get("capabilities"), list) else None,
                "loaded": bool(run), "expires_at": run.get("expires_at") if run else None,
                "size_vram": run.get("size_vram") if run else None, "loaded_size": size,
                "loaded_context": run.get("context_length") if run else None,
            })
        result.sort(key=lambda m: m["name"])
        config = self.config(cached=True)
        models_path = ((config.get("source") or {}).get("models_path")
                       or next((s["value"] for s in config["settings"] if s["name"] == "OLLAMA_MODELS" and s["value"]), None))
        disk = llmtop_sources.disk_free(models_path or "~/.ollama/models") if config.get("local") else None
        return {"models": result, "total_size": sum(m["size"] or 0 for m in result), "disk": disk,
                "loaded": sum(1 for m in result if m["loaded"]), "bench_running": self.busy()}

    def show(self, name):
        name = self._name(name)
        data = llmtop_sources.ollama_request(self.host, "POST", "/api/show", {"model": name}, timeout=10.0)
        info = data.get("model_info") if isinstance(data.get("model_info"), dict) else {}
        keep = ("general.architecture", "general.basename", "general.size_label", "general.license",
                "general.parameter_count", "general.quantization_version")
        meta = {k: _meta_value(v) for k, v in info.items()
                if k in keep or k.endswith((".context_length", ".embedding_length", ".block_count",
                                            ".attention.head_count", ".attention.head_count_kv",
                                            ".expert_count", ".expert_used_count"))}
        result = {"name": name, "details": data.get("details") if isinstance(data.get("details"), dict) else {},
                  "capabilities": data.get("capabilities") if isinstance(data.get("capabilities"), list) else [],
                  "model_info": dict(sorted(meta.items())), "modified_at": data.get("modified_at")}
        for key, limit in _SHOW_LIMITS.items():
            result[key] = _clip(data.get(key), limit)
        return result

    # Downloads -----------------------------------------------------------
    def pull(self, name):
        name = self._name(name)
        self._guard_bench("Herunterladen")
        job = self._new_job(name)
        threading.Thread(target=self._pull_worker, args=(job,), name="llmtop-pull", daemon=True).start()
        return self._job_view(job)

    def _new_job(self, name):
        with self.lock:
            job = self.pulls.get(name)
            if job and job["state"] in ("running", "cancelling"):
                raise RuntimeError(f"{name} wird bereits heruntergeladen")
            done = [k for k, v in self.pulls.items() if v["state"] not in ("running", "cancelling")]
            for key in done[:max(0, len(self.pulls) - MAX_PULL_JOBS + 1)]:
                self.pulls.pop(key, None)
            job = {"model": name, "state": "running", "status": "starte …", "total": 0, "completed": 0,
                   "rate": None, "error": None, "started": time.time(), "finished": None, "_parts": {}}
            self.pulls[name] = job
        return job

    def busy_pulling(self):
        """True, solange ein Download läuft (belastet Netz, Platte und CPU)."""
        with self.lock:
            return self.updating or any(j["state"] in ("running", "cancelling") for j in self.pulls.values())

    def update_all(self):
        """Lädt alle installierten Modelle nacheinander neu; Ollama überträgt nur geänderte Schichten."""
        self._guard_bench("Aktualisieren")
        with self.lock:
            if self.updating:
                raise RuntimeError("Aktualisierung läuft bereits")
            self.updating = True
        try:
            names = [m["name"] for m in (llmtop_sources.http_json(self.host, "/api/tags", timeout=5.0).get("models") or [])
                     if isinstance(m, dict) and isinstance(m.get("name"), str)]
        except Exception:
            with self.lock:
                self.updating = False
            raise
        names = [n for n in sorted(names) if llmtop_sources.valid_model_name(n)]
        threading.Thread(target=self._update_worker, args=(names,), name="llmtop-update", daemon=True).start()
        return {"started": True, "count": len(names)}

    def _digests(self):
        try:
            tags = llmtop_sources.http_json(self.host, "/api/tags", timeout=5.0).get("models") or []
        except Exception:
            return {}
        return {m.get("name"): m.get("digest") for m in tags if isinstance(m, dict)}

    def _update_worker(self, names):
        try:
            for name in names:
                before = self._digests().get(name)
                try:
                    job = self._new_job(name)
                except RuntimeError:
                    continue                       # läuft schon als eigener Download
                self._pull_worker(job)
                with self.lock:
                    if job["state"] == "done":
                        after = self._digests().get(name)
                        job["status"] = "aktualisiert" if before and after and before != after else "bereits aktuell"
        finally:
            with self.lock:
                self.updating = False

    def _pull_worker(self, job):
        last_t, last_done, success = time.monotonic(), 0, False
        try:
            for item in llmtop_sources.ollama_stream(self.host, "/api/pull", {"model": job["model"], "stream": True}):
                if item.get("status") == "success":
                    success = True
                    break
                if job["state"] == "cancelling":
                    break
                if item.get("error"):
                    raise ValueError(str(item["error"]))
                with self.lock:
                    job["status"] = str(item.get("status") or job["status"])[:120]
                    digest = item.get("digest")
                    if digest and isinstance(item.get("total"), (int, float)):
                        job["_parts"][digest] = (item["total"], item.get("completed") or 0)
                        job["total"] = sum(t for t, _c in job["_parts"].values())
                        job["completed"] = sum(c for _t, c in job["_parts"].values())
                    now = time.monotonic()
                    if now - last_t >= 1.0:
                        rate = (job["completed"] - last_done) / (now - last_t)
                        job["rate"] = rate if job["rate"] is None else 0.6 * job["rate"] + 0.4 * rate
                        last_t, last_done = now, job["completed"]
            with self.lock:
                if job["state"] == "cancelling" and not success:
                    job["state"], job["status"] = "cancelled", "abgebrochen"
                else:
                    job["state"], job["status"] = "done", "fertig"
        except Exception as exc:
            with self.lock:
                job["state"], job["error"] = "error", f"{exc}" if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}"
        finally:
            with self.lock:
                job["finished"] = time.time()

    def cancel_pull(self, name):
        name = self._name(name)
        with self.lock:
            job = self.pulls.get(name)
            if not job or job["state"] != "running":
                return False
            job["state"], job["status"] = "cancelling", "wird abgebrochen …"
        return True

    @staticmethod
    def _job_view(job):
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def pull_jobs(self):
        with self.lock:
            return [self._job_view(j) for j in sorted(self.pulls.values(), key=lambda j: -j["started"])]

    def clear_pulls(self):
        with self.lock:
            for key in [k for k, v in self.pulls.items() if v["state"] not in ("running", "cancelling")]:
                del self.pulls[key]

    # Verwaltung ------------------------------------------------------------
    def delete(self, name):
        name = self._name(name)
        self._guard_bench("Löschen")
        llmtop_sources.ollama_request(self.host, "DELETE", "/api/delete", {"model": name}, timeout=30.0)
        return {"deleted": name}

    def copy(self, source, destination):
        source, destination = self._name(source, "source"), self._name(destination, "destination")
        if source == destination:
            raise ValueError("Quelle und Ziel sind gleich")
        llmtop_sources.ollama_request(self.host, "POST", "/api/copy",
                                      {"source": source, "destination": destination}, timeout=30.0)
        return {"copied": destination}

    @staticmethod
    def parameters(values):
        params = {}
        for key, value in (values or {}).items():
            if value in (None, ""):
                continue
            if key not in ADMIN_PARAMS:
                raise ValueError(f"unbekannter Parameter: {key}")
            kind, low, high = ADMIN_PARAMS[key]
            try:
                number = kind(float(value)) if kind is int and float(value).is_integer() else kind(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key}: Zahl erwartet") from None
            if not low <= number <= high:
                raise ValueError(f"{key}: erlaubt {low} bis {high}")
            params[key] = number
        return params

    def create(self, name, base, parameters=None, system=None):
        name, base = self._name(name), self._name(base, "from")
        if name == base:
            raise ValueError("Die Variante braucht einen eigenen Namen")
        self._guard_bench("Anlegen einer Variante")
        payload = {"model": name, "from": base, "stream": False}
        params = self.parameters(parameters)
        if params:
            payload["parameters"] = params
        system = (system or "").strip()
        if len(system) > MAX_SYSTEM_PROMPT:
            raise ValueError(f"System-Prompt höchstens {MAX_SYSTEM_PROMPT} Zeichen")
        if system:
            payload["system"] = system
        if not params and not system:
            raise ValueError("Mindestens einen Parameter oder einen System-Prompt angeben (sonst: Kopieren)")
        llmtop_sources.ollama_request(self.host, "POST", "/api/create", payload, timeout=300.0)
        return {"created": name, "parameters": params}

    def load(self, name, keep_alive=None):
        """Lädt ein Modell; ohne `keep_alive` gilt die Verweildauer des Ollama-Servers."""
        name = self._name(name)
        self._guard_bench("Laden")
        keep = llmtop_sources.keep_alive_value(keep_alive) if keep_alive not in (None, "") else None
        extra = {} if keep is None else {"keep_alive": keep}
        try:
            llmtop_sources.ollama_request(self.host, "POST", "/api/generate",
                                          dict({"model": name, "stream": False}, **extra), timeout=300.0)
        except ValueError as exc:
            if "does not support generate" not in str(exc):
                raise
            # Embedding-Modelle laden über /api/embed
            llmtop_sources.ollama_request(self.host, "POST", "/api/embed",
                                          dict({"model": name, "input": ""}, **extra), timeout=300.0)
        return {"loaded": name, "keep_alive": keep}

    def unload(self, name):
        name = self._name(name)
        self._guard_bench("Entladen")
        try:
            llmtop_sources.ollama_request(self.host, "POST", "/api/generate",
                                          {"model": name, "keep_alive": 0, "stream": False}, timeout=60.0)
        except ValueError as exc:
            if "does not support generate" not in str(exc):
                raise
            llmtop_sources.ollama_request(self.host, "POST", "/api/embed",
                                          {"model": name, "input": "", "keep_alive": 0}, timeout=60.0)
        return {"unloaded": name}

    def config(self, cached=False):
        now = time.monotonic()
        stamp, value = self._config_cache
        if value is None or not cached or now - stamp > 30.0:
            value = llmtop_sources.ollama_server_config(self.host)
            self._config_cache = (now, value)
        return value


# -------------------------------------------------------------------- HTTP --

def allowed_host_names(bind, port, extra=()):
    """Host-Header, die der Server akzeptiert (Schutz gegen DNS-Rebinding)."""
    names = {"localhost", "127.0.0.1", "[::1]"}
    if bind not in ("", "0.0.0.0", "::"):
        names.add(f"[{bind}]" if ":" in bind else bind)
    names |= {str(name).strip().lower() for name in extra if str(name).strip()}
    return names | {f"{name}:{port}" for name in names}


def _host_part(header):
    """Zerlegt einen Host-Header in (Name, Port); None bei ungültigem Wert."""
    value = (header or "").strip().lower()
    if not value:
        return None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        name, rest = value[1:end], value[end + 1:]
        port = rest[1:] if rest.startswith(":") else (None if not rest else "?")
    else:
        name, sep, port = value.partition(":")
        port = port if sep else None
    if port is not None and not port.isdigit():
        return None
    return name, (int(port) if port else None)


def _local_host_names():
    names = {"localhost"}
    try:
        hostname = socket.gethostname().lower()
        names |= {hostname, hostname + ".local", socket.getfqdn().lower()}
    except OSError:
        pass
    return {n for n in names if n}


def wildcard_host_allowed(header, port, extra=()):
    """Host-Prüfung für --web-bind 0.0.0.0/::.

    Erlaubt sind IP-Adressen, `localhost`, der eigene Rechnername (auch `.local`)
    und mit --web-allow-host freigegebene Namen. Fremde DNS-Namen werden
    abgelehnt, damit eine Webseite per DNS-Rebinding weder Seite noch Token lesen kann.
    """
    parts = _host_part(header)
    if parts is None:
        return False
    name, given_port = parts
    if given_port is not None and given_port != port:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    allowed = _local_host_names() | {str(n).strip().lower() for n in extra if str(n).strip()}
    return name in allowed


class WebApp:
    """Bündelt Sampler, Benchmark und Zugriffsprüfung für den Handler."""

    def __init__(self, host, version, use_nvidia=True, bind=DEFAULT_WEB_BIND, port=DEFAULT_WEB_PORT,
                 sampler=None, bench=None, collector_status=None, admin=None, allow_hosts=()):
        self.host = host
        self.allow_hosts = tuple(allow_hosts or ())
        self.version = version
        self.use_nvidia = use_nvidia
        self.bind = bind
        self.port = port
        self.token = secrets.token_urlsafe(24)
        self.sampler = sampler or LiveSampler(host, use_nvidia)
        self.bench = bench or WebBench(host, use_nvidia)
        self.collector_status = collector_status
        self._history_cache = (0.0, None)
        self.admin = admin or OllamaAdmin(host, busy=lambda: self.bench.state.get("running", False))

    def host_allowed(self, header):
        if self.bind in ("0.0.0.0", "::", ""):
            return wildcard_host_allowed(header, self.port, self.allow_hosts)
        return bool(header) and header.lower() in allowed_host_names(self.bind, self.port, self.allow_hosts)

    def status(self):
        snap = self.sampler.snapshot()
        token, _url = llmtop_metrics.collector_config()
        models = snap["ollama"].get("models") or []
        snap["runs"] = [enrich_run(run, models) for run in snap.get("runs") or []]
        snap.update(version=self.version, host=self.host, now=time.time(),
                    collector={"configured": bool(token), "status": self.collector_status},
                    bench_running=self.bench.state.get("running", False))
        return snap

    def history(self, limit=HISTORY_LIMIT):
        now = time.monotonic()
        stamp, cached = self._history_cache
        if cached is None or now - stamp > 2.0:
            models = self.sampler.state["ollama"].get("models") or []
            cached = run_history(HISTORY_LIMIT, models)
            self._history_cache = (now, cached)
        return cached[:max(1, min(HISTORY_LIMIT, limit))]

    def grouped_history(self, limit=HISTORY_LIMIT):
        models = self.sampler.state["ollama"].get("models") or []
        return history_groups(self.history(limit), models)

    def page(self):
        return (PAGE.replace("__TOKEN__", self.token)
                .replace("__VERSION__", self.version or "?"))


STRATA_PREFIX = "strata::"


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        timeout = 60  # hängende oder unvollständige Verbindungen enden von selbst

        server_version = "llmtop-web"
        sys_version = ""

        def log_message(self, fmt, *args):
            log.debug("web %s - " + fmt, self.address_string(), *args)

        def _send(self, status, body, content_type="application/json; charset=utf-8", extra_headers=None):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(status)
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if content_type.startswith("text/html"):
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; style-src 'unsafe-inline'; "
                                 "script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
                                 "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _json(self, status, value):
            self._send(status, json.dumps(value, ensure_ascii=False, default=str))

        def _json_etag(self, value):
            """JSON mit ETag; unveränderte Daten ergeben 304 ohne Inhalt."""
            body = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
            etag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self._send(200, body, extra_headers={"ETag": etag})

        def _guard(self):
            if not app.host_allowed(self.headers.get("Host")):
                self._json(421, {"error": "Host nicht erlaubt"})
                return False
            return True

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            if not self._guard():
                return
            parsed = urllib.parse.urlsplit(self.path)
            path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
            try:
                if path in ("/", "/index.html"):
                    self._send(200, app.page(), "text/html; charset=utf-8")
                elif path == "/api/status":
                    self._json(200, app.status())
                elif path == "/api/history":
                    try:
                        limit = int((query.get("limit") or [HISTORY_LIMIT])[0])
                    except ValueError:
                        limit = HISTORY_LIMIT
                    value = ({"groups": app.grouped_history(limit)}
                             if (query.get("group") or ["0"])[0] == "1" else {"runs": app.history(limit)})
                    self._json_etag(value)
                elif path == "/api/ollama/models":
                    try:
                        self._json(200, app.admin.models())
                    except Exception as exc:
                        self._json(502, {"error": f"Ollama nicht erreichbar: {exc}"})
                elif path == "/api/ollama/show":
                    try:
                        self._json(200, app.admin.show((query.get("model") or [""])[0]))
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                elif path == "/api/ollama/pulls":
                    self._json(200, {"pulls": app.admin.pull_jobs(), "updating": app.admin.updating})
                elif path == "/api/ollama/config":
                    self._json(200, app.admin.config(cached=(query.get("refresh") or ["0"])[0] != "1"))
                elif path == "/api/bench/options":
                    self._json(200, app.bench.options())
                elif path == "/api/bench/state":
                    self._json(200, app.bench.snapshot())
                elif path == "/api/bench/sessions":
                    sessions = llmtop_bench.load_sessions(app.bench.store_path)
                    self._json(200, {"sessions": [session_summary(s) for s in reversed(sessions)]})
                elif path.startswith("/api/bench/export/"):
                    ref = urllib.parse.unquote(path.rsplit("/", 1)[1])
                    fmt = (query.get("format") or ["json"])[0]
                    detail = (query.get("detail") or ["0"])[0] == "1"
                    answers = (query.get("answers") or ["0"])[0] == "1"
                    try:
                        session = llmtop_bench.find_session(llmtop_bench.load_sessions(app.bench.store_path), ref)
                        text = llmtop_bench.export_session(session, fmt, detail, answers)
                    except ValueError as exc:
                        self._json(404 if "nicht gefunden" in str(exc) else 400, {"error": str(exc)})
                        return
                    name = llmtop_bench.export_filename(session, fmt, detail, answers)
                    self._send(200, text, "text/csv; charset=utf-8" if fmt == "csv" else "application/json; charset=utf-8",
                               extra_headers={"Content-Disposition": f'attachment; filename="{name}"'})
                elif path.startswith("/api/bench/sessions/"):
                    ref = urllib.parse.unquote(path.rsplit("/", 1)[1])
                    sessions = llmtop_bench.load_sessions(app.bench.store_path)
                    try:
                        session = llmtop_bench.find_session(sessions, ref)
                    except ValueError as exc:
                        self._json(404, {"error": str(exc)})
                        return
                    self._json(200, session_detail(session, sessions))
                else:
                    self._json(404, {"error": "nicht gefunden"})
            except Exception as exc:  # pragma: no cover - Schutz des Serverthreads
                log.warning("Web-Anfrage %s fehlgeschlagen: %s", path, exc, exc_info=True)
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def do_POST(self):
            if not self._guard():
                return
            supplied = self.headers.get("X-Llmtop-Token") or ""
            if not llmtop_metrics.secret_equal(supplied, app.token):
                self._json(403, {"error": "Token fehlt oder ist ungültig"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self._json(413, {"error": "Anfrage zu groß"})
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}
            except (ValueError, UnicodeDecodeError):
                self._json(400, {"error": "ungültiges JSON"})
                return
            path = urllib.parse.urlsplit(self.path).path
            if not isinstance(body, dict):
                self._json(400, {"error": "JSON-Objekt erwartet"})
                return
            try:
                self._post(path, body)
            except Exception as exc:  # pragma: no cover - Schutz des Serverthreads
                log.warning("Web-Anfrage %s fehlgeschlagen: %s", path, exc, exc_info=True)
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def _post(self, path, body):
            if path == "/api/bench/start":
                try:
                    if app.admin.busy_pulling():
                        raise RuntimeError("Es läuft noch ein Download; er würde die Messung verfälschen")
                    config = app.bench.start(body)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
                else:
                    self._json(202, {"started": True, "config": config})
            elif path == "/api/bench/cancel":
                self._json(200, {"cancelled": app.bench.request_cancel()})
            elif path.startswith("/api/ollama/"):
                self._admin(path[len("/api/ollama/"):], body)
            else:
                self._json(404, {"error": "nicht gefunden"})

        def _admin(self, action, body):
            admin = app.admin
            actions = {
                "pull": lambda: (202, admin.pull(body.get("model"))),
                "pull/cancel": lambda: (200, {"cancelled": admin.cancel_pull(body.get("model"))}),
                "update-all": lambda: (202, admin.update_all()),
                "pull/clear": lambda: (200, {"cleared": admin.clear_pulls() is None}),
                "delete": lambda: (200, admin.delete(body.get("model"))),
                "copy": lambda: (200, admin.copy(body.get("source"), body.get("destination"))),
                "create": lambda: (200, admin.create(body.get("model"), body.get("from"),
                                                     body.get("parameters"), body.get("system"))),
                "load": lambda: (200, admin.load(body.get("model"), body.get("keep_alive"))),
                "unload": lambda: (200, admin.unload(body.get("model"))),
            }
            handler = actions.get(action)
            if handler is None:
                self._json(404, {"error": "nicht gefunden"})
                return
            try:
                status, value = handler()
            except RuntimeError as exc:
                self._json(409, {"error": str(exc)})
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except OSError as exc:
                self._json(502, {"error": f"Ollama nicht erreichbar: {exc}"})
            else:
                self._json(status, value)

    return Handler


def _open_browser(url):
    """Öffnet `url` im Standardbrowser (Standardbibliothek); Fehler sind folgenlos."""
    import webbrowser

    def work():
        try:
            webbrowser.open(url)
        except Exception as exc:  # fehlender Browser darf den Server nie stören
            log.debug("Browser nicht geöffnet: %s", exc)
    threading.Thread(target=work, name="llmtop-browser", daemon=True).start()


def _llmtop_answers(bind, port):
    """True, wenn auf dem belegten Port wirklich eine llmtop-Weboberfläche antwortet."""
    host = {"0.0.0.0": "127.0.0.1", "": "127.0.0.1", "::": "[::1]", "::1": "[::1]"}.get(bind, bind)
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/", timeout=3) as response:
            return b'name="llmtop-token"' in response.read(4096)
    except (OSError, ValueError):
        return False


def serve(host, version, bind=None, port=None, use_nvidia=True, rapl_reader=None,
          collector_status=None, out=None, ready=None, allow_hosts=(), open_browser=False):
    """Startet den Webserver blockierend; Strg-C beendet ihn sauber.

    Mit `open_browser` öffnet er die Seite im Standardbrowser; läuft auf dem Port bereits
    ein Server, wird nur der Browser geöffnet und 0 zurückgegeben.
    """
    import errno
    import sys
    out = out or sys.stdout
    bind = bind or DEFAULT_WEB_BIND
    port = DEFAULT_WEB_PORT if port is None else int(port)
    if not 0 <= port <= 65535:
        raise ValueError("--web-port muss zwischen 0 und 65535 liegen")
    bench = WebBench(host, use_nvidia, rapl_reader=rapl_reader)
    app = WebApp(host, version, use_nvidia, bind, port, bench=bench,
                 collector_status=collector_status, allow_hosts=allow_hosts)
    try:
        server = llmtop_metrics.QuietHTTPServer((bind, port), make_handler(app))
    except OSError as exc:
        if open_browser and exc.errno == errno.EADDRINUSE and _llmtop_answers(bind, port):
            url = f"http://{'localhost' if bind in ('127.0.0.1', '::1', '') else bind}:{port}/"
            print(f"llmtop Web läuft bereits auf {url}", file=out, flush=True)
            _open_browser(url)
            time.sleep(1.0)  # dem Browser-Thread Zeit zum Start lassen
            return 0
        raise
    server.daemon_threads = True
    app.port = server.server_address[1]
    app.sampler.start()
    shown = "localhost" if bind in ("127.0.0.1", "::1") else bind
    print(f"llmtop Web {version} läuft auf http://{shown}:{app.port}/  (Strg-C beendet)", file=out, flush=True)
    if bind not in ("127.0.0.1", "::1", "localhost"):
        print("Hinweis: Die Oberfläche ist im Netzwerk erreichbar; Benchmarks und die "
              "Ollama-Verwaltung (auch Löschen) lassen sich von dort bedienen.", file=out, flush=True)
        if bind in ("0.0.0.0", "::", ""):
            names = ", ".join(sorted(_local_host_names() | set(allow_hosts or ()))) or "–"
            print(f"Erlaubte Host-Namen: IP-Adressen, {names} (weitere mit --web-allow-host).",
                  file=out, flush=True)
    if open_browser:
        _open_browser(f"http://{shown}:{app.port}/")
    if ready is not None:
        ready(app, server)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        app.bench.request_cancel()
        app.sampler.stop()
        server.server_close()
        if app.bench.thread is not None:
            app.bench.thread.join(timeout=10.0)
    return 0


# ------------------------------------------------------------------- Seite --
# Eine Seite, eingebettetes CSS/JS, keine externen Ressourcen (läuft offline).

PAGE = r"""<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="llmtop-token" content="__TOKEN__">
<title>llmtop</title>
<style>
:root{
  --page-max:2400px;--gutter:clamp(12px,1.4vw,28px);
  --bg:#141718;--panel:#1b1f20;--panel2:#202526;--line:#2b3133;--line2:#353c3e;
  --text:#d5dbdb;--dim:#8a9699;--faint:#838f92;
  --cyan:#00c7ae;--cyan-ink:#062b26;
  --green:#46c46c;--amber:#e8b13a;--orange:#ef8a3c;--red:#ef5b5b;--yellow:#d9c84a;
  --mono:ui-monospace,"JetBrains Mono","DejaVu Sans Mono","Cascadia Mono",Menlo,Consolas,monospace;
  --sans:system-ui,-apple-system,"Segoe UI","Noto Sans",Roboto,"Helvetica Neue",Arial,sans-serif;
  color-scheme:dark;
}
@media (prefers-color-scheme:light){:root:not([data-theme="dark"]){
  --bg:#f3f5f5;--panel:#ffffff;--panel2:#f7f9f9;--line:#dfe4e5;--line2:#cfd6d8;
  --text:#1b2224;--dim:#4f5b5f;--faint:#667275;--cyan:#00796c;--cyan-ink:#e6f6f3;
  --green:#1f8442;--amber:#8f6608;--orange:#ad5210;--red:#cf3a3a;--yellow:#9a8a12;color-scheme:light;}}
:root[data-theme="light"]{
  --bg:#f3f5f5;--panel:#ffffff;--panel2:#f7f9f9;--line:#dfe4e5;--line2:#cfd6d8;
  --text:#1b2224;--dim:#4f5b5f;--faint:#667275;--cyan:#00796c;--cyan-ink:#e6f6f3;
  --green:#1f8442;--amber:#8f6608;--orange:#ad5210;--red:#cf3a3a;--yellow:#9a8a12;color-scheme:light;}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 var(--sans)}
html{overflow-x:clip}
body{min-height:100vh}
.mono,td.n,.num{font-family:var(--mono);font-variant-numeric:tabular-nums}
button,input,select{font:inherit;color:inherit}
a{color:var(--cyan)}
/* Kopfzeile */
header{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line)}
.bar{display:flex;align-items:center;gap:20px;max-width:var(--page-max);margin:0 auto;padding:10px var(--gutter);flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px;font-family:var(--mono);font-weight:700;letter-spacing:.02em}
.logo{width:26px;height:26px;border:2px solid var(--cyan);outline:1px solid var(--cyan);outline-offset:-6px;
  display:grid;place-items:center;font-size:9px;color:var(--cyan);line-height:1}
.brand .ver{color:var(--dim);font-weight:400}
nav{display:flex;gap:2px}
nav button{background:none;border:0;padding:6px 12px;border-radius:4px;color:var(--dim);cursor:pointer}
nav button:hover{color:var(--text);background:var(--panel)}
nav button[aria-selected="true"]{color:var(--text);background:var(--panel2);box-shadow:inset 0 -2px 0 var(--cyan)}
nav kbd{font-family:var(--mono);font-size:11px;color:var(--faint);margin-left:6px}
.status{margin-left:auto;display:flex;gap:16px;align-items:center;font-size:12.5px;color:var(--dim);flex-wrap:wrap}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--faint);margin-right:6px;vertical-align:1px}
.dot.ok{background:var(--green)}.dot.warn{background:var(--amber)}.dot.err{background:var(--red)}
.dot.live{background:var(--cyan);animation:pulse 1.4s ease-in-out infinite}
@keyframes pulse{50%{opacity:.35}}
.iconbtn{background:none;border:1px solid var(--line);border-radius:4px;padding:3px 8px;cursor:pointer;color:var(--dim)}
.iconbtn:hover{color:var(--text);border-color:var(--line2)}
a.iconbtn{text-decoration:none;display:inline-block;font-size:12px}
main{max-width:var(--page-max);margin:0 auto;padding:20px var(--gutter)}
/* Panels */
.grid{display:grid;gap:16px}
.g-mon{grid-template-columns:minmax(340px,clamp(360px,28%,520px)) minmax(0,1fr)}
@media (max-width:1000px){.g-mon{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:6px}
.ph{display:flex;align-items:baseline;gap:10px;padding:10px 14px;border-bottom:1px solid var(--line)}
.ph h2{margin:0;font-size:12px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--cyan)}
.ph .sub{color:var(--faint);font-size:12px;font-family:var(--mono)}
.ph .right{margin-left:auto;display:flex;gap:8px;align-items:center}
.pb{padding:12px 14px}
.empty{color:var(--faint);padding:18px 14px;font-size:13px}
/* Messzeilen im TUI-Stil */
.meter{display:grid;grid-template-columns:62px minmax(80px,1fr) 64px;align-items:center;gap:10px;padding:5px 0}
.meter .lbl{color:var(--dim);font-size:12.5px}
.meter .val{text-align:right;font-family:var(--mono);font-size:13px}
.track{position:relative;height:14px;display:flex;align-items:center;font-family:var(--mono);color:var(--cyan);font-size:13px}
.track .in{position:relative;flex:1;height:6px;margin:0 3px;background:var(--panel2);border-radius:1px;overflow:hidden;
  background-image:linear-gradient(90deg,transparent calc(25% - 1px),var(--line) calc(25% - 1px),var(--line) 25%,transparent 25%,transparent calc(50% - 1px),var(--line) calc(50% - 1px),var(--line) 50%,transparent 50%,transparent calc(75% - 1px),var(--line) calc(75% - 1px),var(--line) 75%,transparent 75%)}
.track .fill{position:absolute;inset:0 auto 0 0;width:0;transition:width .35s ease}
.meta{color:var(--faint);font-size:12px;font-family:var(--mono);padding:0 0 4px 72px}
.sec+.sec{border-top:1px solid var(--line)}
.sh{display:flex;gap:10px;align-items:baseline;padding:10px 14px 0;font-size:11.5px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--dim)}
.sh .sub{font-family:var(--mono);font-weight:400;letter-spacing:0;text-transform:none;color:var(--faint);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sec .pb{padding-top:6px}
.charts{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr))}
.chart{padding:12px 14px 10px;border-right:1px solid var(--line);border-bottom:1px solid var(--line);margin:0 -1px -1px 0}
.chart .ch{display:flex;align-items:baseline;gap:8px;margin-bottom:6px}
.chart .ch .t{font-size:12.5px;color:var(--dim);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.chart .ch .v{margin-left:auto;font-family:var(--mono);font-size:15px;white-space:nowrap}
.chart .plot{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px}
.chart svg{display:block;width:100%;height:64px}
.chart .ya{display:flex;flex-direction:column;justify-content:space-between;font-family:var(--mono);font-size:10.5px;color:var(--faint);text-align:right;height:64px;line-height:1}
.chart .xa{display:flex;justify-content:space-between;font-family:var(--mono);font-size:10.5px;color:var(--faint);margin-top:4px;padding-right:30px}
.chart.na svg{opacity:.4}
.block+.block{border-top:1px solid var(--line);margin-top:10px;padding-top:10px}
.bhead{display:flex;gap:8px;align-items:baseline;margin-bottom:4px}
.bhead b{font-weight:600}
.bhead .src{margin-left:auto;font-family:var(--mono);font-size:11.5px;color:var(--faint)}
.c-green{color:var(--green)}.c-amber{color:var(--amber)}.c-orange{color:var(--orange)}.c-red{color:var(--red)}.c-dim{color:var(--dim)}.c-cyan{color:var(--cyan)}
.bg-green{background:var(--green)}.bg-amber{background:var(--amber)}.bg-orange{background:var(--orange)}.bg-red{background:var(--red)}.bg-dim{background:var(--faint)}.bg-cyan{background:var(--cyan)}
/* Modellkarten */
.model{padding:12px 14px;border-bottom:1px solid var(--line)}
.model:last-child{border-bottom:0}
.model .top{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}
.model .name{font-family:var(--mono);font-weight:600;text-decoration:underline;text-decoration-color:var(--line2);text-underline-offset:3px}
.tag{font-family:var(--mono);font-size:11.5px;color:var(--dim);border:1px solid var(--line);border-radius:3px;padding:0 5px}
.model .unload{margin-left:auto;font-family:var(--mono);font-size:12px;color:var(--faint)}
.split{display:flex;height:6px;border-radius:1px;overflow:hidden;margin:9px 0 5px;background:var(--panel2)}
.split span{display:block;height:100%}
.legend{display:flex;gap:16px;font-size:12px;color:var(--dim);font-family:var(--mono);flex-wrap:wrap}
.legend i{display:inline-block;width:8px;height:8px;margin-right:5px;border-radius:1px;vertical-align:0}
/* Tabellen */
.tbl-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th{font-weight:500;color:var(--dim);text-align:left;font-size:11.5px;letter-spacing:.04em;text-transform:uppercase;
  padding:7px 8px;border-bottom:1px solid var(--line);white-space:nowrap;position:sticky;top:0;background:var(--panel)}
th.n,td.n{text-align:right}
th.sort{cursor:pointer;user-select:none}
th.sort:hover{color:var(--text)}
th.active{color:var(--cyan)}
td{padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap;vertical-align:middle}
th:first-child,td:first-child{padding-left:12px}th:last-child,td:last-child{padding-right:12px}
tbody tr:last-child td{border-bottom:0}
tbody tr.click{cursor:pointer}
tbody tr.click:hover td{background:var(--panel2)}
tbody tr.sel td{background:var(--panel2);box-shadow:inset 0 0 0 0 var(--cyan)}
tbody tr.sel td:first-child{box-shadow:inset 2px 0 0 var(--cyan)}
td.trunc{max-width:260px;overflow:hidden;text-overflow:ellipsis}
.pill{display:inline-block;font-size:11.5px;padding:0 6px;border-radius:3px;border:1px solid currentColor;line-height:17px}
.mini{display:inline-block;width:56px;height:5px;background:var(--panel2);vertical-align:middle;margin-left:8px;border-radius:1px;overflow:hidden}
.mini span{display:block;height:100%}
/* Kennzahlen */
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));border-bottom:1px solid var(--line)}
.kpi{padding:12px 14px;border-right:1px solid var(--line)}
.kpi:last-child{border-right:0}
.kpi .k{font-size:11.5px;color:var(--dim);text-transform:uppercase;letter-spacing:.05em}
.kpi .v{font-family:var(--mono);font-size:20px;margin-top:2px;overflow-wrap:anywhere}
.kpi .v small{font-size:12px;color:var(--faint);margin-left:4px}
/* Formularteile */
.toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 14px;border-bottom:1px solid var(--line)}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:4px;overflow:hidden}
.seg button{background:none;border:0;padding:4px 10px;cursor:pointer;color:var(--dim);font-size:12.5px}
.seg button+button{border-left:1px solid var(--line)}
.seg button[aria-pressed="true"]{background:var(--panel2);color:var(--text);box-shadow:inset 0 -2px 0 var(--cyan)}
input[type=search],input[type=number],select{background:var(--panel2);border:1px solid var(--line);border-radius:4px;padding:4px 8px;min-width:0}
input:focus-visible,select:focus-visible,button:focus-visible{outline:2px solid var(--cyan);outline-offset:1px}
.btn{border:1px solid var(--line2);background:var(--panel2);border-radius:4px;padding:6px 14px;cursor:pointer}
.btn:hover{border-color:var(--dim)}
.btn.primary{background:var(--cyan);border-color:var(--cyan);color:var(--cyan-ink);font-weight:600}
.btn.primary:hover{filter:brightness(1.08)}
.btn.danger{border-color:var(--red);color:var(--red);background:none}
.btn:disabled{opacity:.45;cursor:not-allowed;filter:none}
label.chk{display:flex;gap:8px;align-items:center;cursor:pointer;padding:3px 0}
input[type=checkbox]{accent-color:var(--cyan);width:14px;height:14px;margin:0}
.field{display:grid;grid-template-columns:104px minmax(0,1fr);gap:10px;align-items:center;padding:5px 0}
.field>span{color:var(--dim);font-size:12.5px}
.hint{color:var(--faint);font-size:12px}
.err{color:var(--red);font-size:13px}
/* Benchmark */
.g-bench{grid-template-columns:clamp(340px,22%,460px) minmax(0,1fr);align-items:start}
.g-result{grid-template-columns:minmax(0,1fr)}
/* Lange Texte kürzen (Tooltip zeigt alles), statt die Tabelle zu verbreitern */
td.col-source_label{max-width:clamp(150px,17vw,380px);overflow:hidden;text-overflow:ellipsis}
td.wrap{white-space:normal;min-width:110px}
td.wrap .cap{display:inline-block;margin:1px 3px 1px 0}
/* Schmalere Fenster: weniger wichtige Zahlenspalten ausblenden (Details im Detailfenster) */
@media (max-width:1600px){.col-prefill_rate,.col-prompt_tokens{display:none}}
td.qcell{max-width:150px;overflow:hidden;text-overflow:ellipsis}
td.hintcell{white-space:nowrap;max-width:210px;overflow:hidden;text-overflow:ellipsis}
#bench-models td.wrap{min-width:150px}
.only-small{display:none}
label.chk.none{color:var(--faint);cursor:default}
@media (max-width:1400px){#lead .col-prefill,#lead .col-load{display:none}
  .g-bench{grid-template-columns:clamp(300px,24%,330px) minmax(0,1fr)}#lead .mini{width:36px;margin-left:6px}}
@media (min-width:2100px){.g-result.with-heat{grid-template-columns:minmax(0,1.45fr) minmax(0,1fr);align-items:start}.g-result #task-panel{grid-column:1/-1}}
@media (max-width:1280px){.g-bench{grid-template-columns:310px minmax(0,1fr)}}
.grid>*{min-width:0}
@media (max-width:1000px){.g-bench{grid-template-columns:1fr}.side{position:static!important;max-height:none!important}.sessions{max-height:260px}
  .only-small{display:inline-block}body[data-bench="new"] .side:not(.show) .sessions,body[data-bench="run"] .side:not(.show) .sessions{display:none}}
.side{position:sticky;top:72px;max-height:calc(100vh - 92px);display:flex;flex-direction:column;overflow:hidden}
.side .sessions{flex:1;overflow:auto;min-height:0}
.btn.sm{padding:3px 10px;font-size:12.5px}
.mtable{max-height:min(300px,34vh);overflow:auto;border-bottom:1px solid var(--line)}
.mtable td,.mtable th{padding:5px 10px}
.mtable tr.off td{color:var(--dim)}
.cap{font-family:var(--mono);font-size:11px;color:var(--dim);border:1px solid var(--line);border-radius:3px;padding:0 4px;margin-right:3px}
.cfg{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1fr)}
.cfg section{padding:10px 14px 12px;border-right:1px solid var(--line)}
.cfg section:last-child{border-right:0}
.cfg h3{margin:0 0 6px;font-size:11.5px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--dim)}
.cfg .field{grid-template-columns:112px minmax(0,1fr);padding:2px 0}
.cfg input[type=number],.cfg input[type=text],.cfg select{width:100%}
.cfg .field.changed>span{color:var(--cyan)}
.cfg .field.changed>span::before{content:"● ";font-size:9px;vertical-align:1px}
.cfg .field .unit{font-family:var(--mono);font-size:11px;color:var(--faint)}
input[type=text]{background:var(--panel2);border:1px solid var(--line);border-radius:4px;padding:4px 8px;min-width:0}
/* Erweiterte Einstellungen (eingeklappt) */
.adv{border-top:1px solid var(--line)}
.adv>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:10px;padding:9px 14px;user-select:none}
.adv>summary::-webkit-details-marker{display:none}
.adv>summary:hover{background:var(--panel2)}
.adv>summary .tw{font-family:var(--mono);color:var(--cyan);width:12px;transition:transform .15s ease;display:inline-block}
.adv[open]>summary .tw{transform:rotate(90deg)}
.adv>summary b{font-size:11.5px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--dim)}
.adv>summary .s{font-family:var(--mono);font-size:12px;color:var(--faint);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.adv>summary .s.on{color:var(--cyan)}
.adv .advbody{padding:4px 14px 12px}
.adv .advbody .pgrid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0 22px}
.adv .advbody .field{grid-template-columns:112px minmax(0,1fr);padding:2px 0}
.adv .advbody .field.changed>span{color:var(--cyan)}
.adv .advbody .field.changed>span::before{content:"● ";font-size:9px;vertical-align:1px}
.adv .advbody input{width:100%}
.adv .advfoot{display:flex;gap:10px;align-items:center;margin-top:8px}
@media (max-width:1100px){.adv .advbody .pgrid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:640px){.adv .advbody .pgrid{grid-template-columns:1fr}}
@media (max-width:640px){.cfg{grid-template-columns:1fr}.cfg section{border-right:0;border-top:1px solid var(--line)}}
.cfgfoot{display:flex;align-items:center;gap:14px;flex-wrap:wrap;padding:10px 14px;border-top:1px solid var(--line)}
.cfgfoot .err:empty,.cfgfoot .hint:empty{display:none}
.cfgfoot #param-note,.cfgfoot #bench-error{flex:1 1 300px;min-width:0}
.cfgfoot #bench-estimate,.cfgfoot #bench-start{white-space:nowrap;flex:none}
.cats{display:grid;grid-template-columns:1fr 1fr;gap:0 14px;margin-top:4px}
.cats label.chk{padding:2px 0;font-size:13px}
.cats .cnt{color:var(--faint);font-family:var(--mono);font-size:11px;margin-left:auto}
.jsrc{display:grid;gap:3px;margin:6px 0 2px;padding:6px 8px;border:1px solid var(--line);border-radius:4px;background:var(--panel2);font-size:12.5px}
.jsrc .r{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;align-items:baseline}
.jsrc .r .t{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#judge-info:empty,#judge-sources:empty{display:none}
.srow{padding:8px 14px;border-bottom:1px solid var(--line);cursor:pointer}
.sday{padding:6px 14px 4px;font-size:11px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--faint);
  background:var(--panel);position:sticky;top:0;z-index:1;border-bottom:1px solid var(--line)}
.scard{padding:10px 14px 9px}
.scard .l1{display:flex;gap:8px;align-items:baseline;font-family:var(--mono);font-size:12.5px}
.scard .l1 .tm{color:var(--text)}
.scard .l1 .st{margin-left:auto;font-size:11.5px}
.scard .mres{display:grid;grid-template-columns:minmax(0,1fr) 46px 40px 58px;gap:2px 8px;align-items:center;margin:7px 0 6px;font-size:12px}
.scard .mres .mn{font-family:var(--mono);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--dim)}
.scard .mres .mn.best{color:var(--text)}
.scard .mres .q{font-family:var(--mono);text-align:right}
.scard .mres .qb{height:4px;background:var(--panel2);border-radius:1px;overflow:hidden}
.scard .mres .qb span{display:block;height:100%}
.scard .mres .t{font-family:var(--mono);text-align:right;color:var(--faint);font-size:11.5px}
.scard .more{font-size:11.5px;color:var(--faint);margin:-2px 0 4px}
.scard .l3{display:flex;flex-wrap:wrap;gap:4px 10px;font-family:var(--mono);font-size:11.5px;color:var(--faint)}
.scard .l3 .pp{color:var(--cyan)}
.srow:hover{background:var(--panel2)}
.srow.sel{background:var(--panel2);box-shadow:inset 2px 0 0 var(--cyan)}
.srow.live{border-top:1px solid var(--line)}
.srow .l1{display:flex;gap:8px;font-family:var(--mono);font-size:12px}
.srow .l1 .st{margin-left:auto;font-size:11.5px}
.srow .l2{color:var(--faint);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.runsplit{grid-template-columns:minmax(0,1fr) 250px;gap:0;border-top:1px solid var(--line)}
.runsplit #run-sensors{border-left:1px solid var(--line)}
@media (max-width:800px){.runsplit{grid-template-columns:1fr}.runsplit #run-sensors{border-left:0;border-top:1px solid var(--line)}}
/* Aktueller Run */
.crhead{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;padding:10px 14px 0}
.crhead .name{font-family:var(--mono);font-weight:600}
.crkpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));margin-top:8px;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.crkpis>div{padding:9px 14px;border-right:1px solid var(--line);min-width:0}
.crkpis>div:last-child{border-right:0}
.crkpis .k{font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:.05em}
.crkpis .v{font-family:var(--mono);font-size:16px;margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.crkpis .bar1{display:block;height:4px;margin-top:5px;background:var(--panel2);border-radius:1px;overflow:hidden}
.crkpis .bar1 span{display:block;height:100%}
.crkpis .v small{font-size:11px;color:var(--faint);margin-left:3px}
.crempty{padding:22px 14px;color:var(--faint);font-size:13px}
.crempty b{display:block;color:var(--dim);font-weight:500;margin-bottom:4px}
.chart .nodata{height:64px;display:grid;place-items:center;font-size:12px;color:var(--faint);border:1px dashed var(--line);border-radius:3px}
.progress{height:8px;background:var(--panel2);border-radius:1px;overflow:hidden}
.progress span{display:block;height:100%;background:var(--cyan);transition:width .4s ease}
.runhead{display:flex;gap:28px;flex-wrap:wrap;margin:12px 0 4px}
.runhead div .k{font-size:11.5px;color:var(--dim);text-transform:uppercase;letter-spacing:.05em}
.runhead div .v{font-family:var(--mono)}
.log{max-height:360px;overflow:auto;font-family:var(--mono);font-size:12.5px}
.log div{display:grid;grid-template-columns:20px minmax(120px,1.2fr) 120px 64px 70px minmax(0,2fr);gap:10px;padding:3px 14px;border-bottom:1px solid var(--line)}
.log div span:last-child{color:var(--faint);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.heat td.h{text-align:center;font-family:var(--mono);font-size:12px;min-width:48px}
.heat th{white-space:normal;hyphens:auto;overflow-wrap:anywhere;vertical-align:bottom;min-width:48px}
.heat td.h span{display:block;padding:3px 0;border-radius:2px}
.answer{white-space:pre-wrap;font-family:var(--mono);font-size:12px;background:var(--panel2);border:1px solid var(--line);
  border-radius:4px;padding:10px;max-height:300px;overflow:auto;margin:4px 0 8px}
.kv{display:grid;grid-template-columns:170px 1fr;gap:2px 12px;font-size:13px}
.kv dt{color:var(--dim)}.kv dd{margin:0;font-family:var(--mono);overflow-wrap:anywhere}
.note{border-left:2px solid var(--amber);padding:6px 10px;color:var(--amber);font-size:12.5px;background:var(--panel2);margin:6px 0}
.drawer{position:fixed;top:0;right:0;bottom:0;width:min(clamp(460px,32vw,760px),100%);background:var(--panel);border-left:1px solid var(--line2);
  transform:translateX(100%);transition:transform .2s ease;z-index:20;display:flex;flex-direction:column}
.drawer.open{transform:none}
.drawer .ph{flex:none}
.drawer .pb{overflow:auto}
.hidden{display:none!important}
tr.grp td{font-weight:500}
#run-queue tr.tot td{border-top:1px solid var(--line);color:var(--dim)}
tr.grp.open td{background:var(--panel2)}
tr.child td{background:color-mix(in srgb, var(--panel2) 55%, transparent);font-size:12.5px}
tr.child td:first-child{box-shadow:inset 2px 0 0 color-mix(in srgb, var(--cyan) 45%, transparent);padding-left:30px}
.caret{display:inline-block;width:14px;color:var(--cyan);font-family:var(--mono)}
.gcnt{font-family:var(--mono);font-size:11.5px;color:var(--cyan);border:1px solid color-mix(in srgb, var(--cyan) 40%, transparent);border-radius:3px;padding:0 4px}
tr .gd{font-size:11.5px;padding:1px 6px;opacity:.75}
tr:hover .gd{opacity:1}
.dh{color:var(--cyan);font-size:12px;letter-spacing:.08em;text-transform:uppercase;margin:16px 0 6px}
.sym{font-family:var(--mono);width:14px;display:inline-block;text-align:center}
footer{max-width:var(--page-max);margin:0 auto;padding:6px var(--gutter) 24px;color:var(--faint);font-size:12px;font-family:var(--mono)}
/* Ollama-Verwaltung */
.g-adm{grid-template-columns:minmax(0,1fr) clamp(420px,30%,620px);align-items:start}
@media (max-width:1360px){.g-adm{grid-template-columns:1fr}}
.pullbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 14px;border-bottom:1px solid var(--line)}
.pullbar input[type=text]{flex:1 1 220px}
.acts{display:flex;gap:4px;justify-content:flex-end}
#adm-models td.mono{white-space:normal;min-width:250px}
@media (max-width:1100px){#adm-models .opt{display:none}}
.acts .iconbtn{font-size:12px;padding:1px 7px}
.acts .iconbtn.del:hover{color:var(--red);border-color:var(--red)}
.job{padding:9px 14px;border-bottom:1px solid var(--line)}
.job:last-child{border-bottom:0}
.job .l1{display:flex;gap:8px;align-items:baseline;font-size:12.5px}
.job .l1 b{font-family:var(--mono);font-weight:600}
.job .l1 .st{margin-left:auto;font-family:var(--mono);font-size:11.5px;color:var(--faint)}
.job .progress{margin:6px 0 4px}
.job .l3{display:flex;gap:12px;font-family:var(--mono);font-size:11.5px;color:var(--faint)}
.envt td{vertical-align:top;white-space:normal}
.envt td.nm{font-family:var(--mono);font-size:12px;white-space:nowrap}
.envt td.cur{font-family:var(--mono);font-size:12px}
.envt td .h{display:block;color:var(--faint);font-size:11.5px}
.envt input{width:100%;font-family:var(--mono);font-size:12px}
.envt tr.chg td.nm{color:var(--cyan)}
.snip{white-space:pre-wrap;overflow-wrap:anywhere;font-family:var(--mono);font-size:12px;background:var(--panel2);border:1px solid var(--line);border-radius:4px;padding:10px;overflow:auto;margin:6px 0}
.form .field{grid-template-columns:120px minmax(0,1fr)}
.form input,.form textarea,.form select{width:100%}
textarea{background:var(--panel2);border:1px solid var(--line);border-radius:4px;padding:6px 8px;font:12px/1.4 var(--mono);color:inherit;resize:vertical}
.pgrid2{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}
.pgrid2 .field{grid-template-columns:100px minmax(0,1fr)}
@media (max-width:640px){#bench-result .ph .right .hint{display:none}.pgrid2{grid-template-columns:1fr}}
/* Aktionen der Modellliste bleiben auch bei waagerechtem Scrollen sichtbar */
#adm-models td:last-child,#adm-models th:last-child{position:sticky;right:0;background:var(--panel);box-shadow:-1px 0 0 var(--line)}
#adm-models tr.click:hover td:last-child{background:var(--panel2)}
/* Tippflächen auf Touchgeräten */
@media (max-width:640px),(pointer:coarse){.iconbtn,.acts .iconbtn,.seg button,.btn.sm,select,input[type=text],input[type=search],input[type=number]{min-height:32px}
  label.chk{min-height:32px}tr .gd{padding:4px 10px}}
@media (max-width:640px){.ph{flex-wrap:wrap}.ph .right{flex-wrap:wrap;margin-left:0}#view-new .ph .right{width:100%}}
@media (max-width:640px){nav kbd{display:none}nav button{padding:6px 9px}#adm-models td.mono{min-width:170px}}
/* Runs: ein Scrollbereich (Tabelle), keine zweite Seitenleiste */
body[data-tab="runs"] footer{display:none}
#run-table{overflow:auto}
@media (min-width:641px){#tab-runs>.panel{display:flex;flex-direction:column;height:calc(100vh - var(--hdr, 57px) - 40px)}#run-table{flex:1;min-height:0}}
/* Server nicht erreichbar: Werte als veraltet kennzeichnen */
body.stale main{opacity:.55;filter:grayscale(.5)}
.drawer:not(.open){visibility:hidden;transition:transform .2s ease,visibility 0s .2s}
tr.click:focus-visible td,.srow:focus-visible,th.sort:focus-visible{outline:2px solid var(--cyan);outline-offset:-2px}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
#bench-result .kpis{grid-template-columns:repeat(auto-fit,minmax(130px,1fr))}
@media (max-width:640px){.charts{grid-template-columns:repeat(2,minmax(0,1fr))}.chart{padding:10px}.chart .xa span:nth-child(2){display:none}main{padding:12px}.bar{padding:8px 12px;gap:10px}.status{margin-left:0}.meta{padding-left:0}}
</style>
</head>
<body>
<header>
 <div class="bar">
  <div class="brand"><div class="logo" aria-hidden="true">&gt;_</div>llmtop <span class="ver">__VERSION__</span></div>
  <nav role="tablist" aria-label="Bereiche">
   <button role="tab" id="tabbtn-monitor" aria-controls="tab-monitor" data-tab="monitor" aria-selected="true" tabindex="0">Monitor<kbd>1</kbd></button>
   <button role="tab" id="tabbtn-runs" aria-controls="tab-runs" data-tab="runs" aria-selected="false" tabindex="-1">Runs<kbd>2</kbd></button>
   <button role="tab" id="tabbtn-bench" aria-controls="tab-bench" data-tab="bench" aria-selected="false" tabindex="-1">Benchmark<kbd>3</kbd></button>
   <button role="tab" id="tabbtn-ollama" aria-controls="tab-ollama" data-tab="ollama" aria-selected="false" tabindex="-1">Ollama<kbd>4</kbd></button>
  </nav>
  <div class="status">
   <span id="st-ollama"><span class="dot"></span>Ollama …</span>
   <span id="st-collector"><span class="dot"></span>Collector</span>
   <span id="st-bench" class="hidden"><span class="dot live"></span>Benchmark läuft</span>
   <span id="st-clock" class="mono"></span>
   <button class="iconbtn" id="theme" title="Hell/Dunkel umschalten" aria-label="Hell/Dunkel umschalten"><svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true" style="display:block"><circle cx="6" cy="6" r="5" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M6 1a5 5 0 0 1 0 10z" fill="currentColor"/></svg></button>
  </div>
 </div>
</header>

<main>
<!-- ======================= Monitor ======================= -->
<!-- Nur aktuelle Daten: Status, aktueller Run, geladene Modelle, Verlauf der letzten zwei Minuten. -->
<section id="tab-monitor" role="tabpanel" aria-labelledby="tabbtn-monitor">
 <div class="grid g-mon">
  <div class="panel" style="align-self:start">
   <div class="ph"><h2>Status</h2><span class="sub">aktuelle Werte</span></div>
   <div class="sec"><div class="sh"><span>System</span><span class="sub" id="cpu-name"></span></div><div class="pb" id="sys"></div></div>
   <div class="sec"><div class="sh"><span>GPU</span><span class="sub" id="gpu-count"></span></div><div class="pb" id="gpus"></div></div>
  </div>
  <div class="grid" style="align-content:start">
   <div class="panel">
    <div class="ph"><h2>Aktueller Run</h2><span class="sub" id="cr-sub"></span><span class="right" id="cr-pick"></span></div>
    <div id="cr-body"></div>
   </div>
   <div class="panel">
    <div class="ph"><h2>Geladene Modelle</h2><span class="sub" id="ollama-host"></span><span class="right sub" id="ollama-count"></span></div>
    <div id="models"></div>
   </div>
   <!-- Verlauf in der rechten Spalte: füllt den Platz neben dem Status-Panel -->
   <div class="panel">
    <div class="ph"><h2>Verlauf</h2><span class="sub">System · letzte 2 Minuten · 1 s</span></div>
    <div class="charts" id="charts"></div>
   </div>
  </div>
 </div>
</section>

<!-- ======================= Runs ======================= -->
<section id="tab-runs" class="hidden" role="tabpanel" aria-labelledby="tabbtn-runs">
 <div class="panel">
  <div class="kpis" id="run-kpis"></div>
  <div class="toolbar">
   <div class="seg" id="run-sources" role="group" aria-label="Quelle"></div>
   <input type="search" id="run-filter" placeholder="Modell filtern" aria-label="Runs nach Modell filtern" style="width:200px">
   <button class="iconbtn" id="grp-toggle">alle aufklappen</button>
   <span class="hint" id="run-count" style="margin-left:auto"></span>
  </div>
  <div class="tbl-wrap" id="run-table"></div>
 </div>
</section>

<!-- ======================= Benchmark ======================= -->
<section id="tab-bench" class="hidden" role="tabpanel" aria-labelledby="tabbtn-bench">
 <div class="grid g-bench">
  <aside class="panel side">
   <div class="ph"><h2>Benchmark</h2><span class="right"><button class="btn primary sm" id="nav-new">+ Neuer Lauf</button></span></div>
   <div id="side-run" class="srow live hidden" tabindex="0" role="button" aria-label="Laufenden Benchmark anzeigen"></div>
   <div class="sh" style="padding-bottom:8px"><span>Sitzungen</span><span class="sub" id="session-count"></span><button class="iconbtn only-small" id="side-toggle" aria-expanded="false" style="margin-left:auto">anzeigen</button></div>
   <div class="sessions" id="sessions"><div class="empty">Keine Sitzungen.</div></div>
  </aside>
  <div class="bench-main">
   <!-- Neuer Lauf -->
   <div class="panel hidden" id="view-new">
    <div class="ph"><h2>Neuer Lauf</h2><span class="sub" id="model-hint">Modelle</span>
     <span class="right"><button class="iconbtn" id="sel-all">alle</button><button class="iconbtn" id="sel-none">keine</button>
      <select id="bench-backend" class="iconbtn" title="Filter der Modellliste; Modelle beider Quellen lassen sich in einem Lauf vergleichen (Strata: Key in LLMTOP_STRATA_KEY)"><option value="all">alle Quellen</option><option value="ollama">nur Ollama</option><option value="strata">nur Strata</option></select>
      <button class="iconbtn" id="bench-rescan" title="Modelle neu einlesen">neu einlesen</button></span></div>
    <div class="tbl-wrap mtable" id="bench-models"><div class="empty">Lade Modelle …</div></div>
    <div class="cfg">
     <section>
      <h3>Aufgaben</h3>
      <div class="field"><span>Profil</span><div class="seg" id="bench-profile">
       <button data-v="quick" aria-pressed="true" title="je Kategorie eine schwere Aufgabe (9)">quick</button><button data-v="full" aria-pressed="false" title="zwei schwere Aufgaben je Kategorie (19)">full</button><button data-v="hard" aria-pressed="false" title="alle Aufgaben bis zu den schwersten (30)">hard</button></div></div>
      <div class="cats" id="bench-cats"></div>
     </section>
     <section>
      <h3>Ablauf</h3>
      <div class="field"><span>Preset</span><select id="bench-preset" title="Belegt Profil, Aufgaben, Ablauf und Modellparameter vor"></select></div>
      <div class="hint" id="preset-info"></div>
      <div class="field"><span>Wiederholungen</span><input type="number" id="bench-repeat" min="1" max="10" value="1"></div>
      <div class="field"><span>Pause (s)</span><input type="number" id="bench-cooldown" min="0" max="3600" value="0"></div>
      <div class="field"><span>Judge</span><select id="bench-judge" title="Bewertet offene Aufgaben: lokales Ollama-Modell oder lokal installiertes Agent-CLI"><option value="">ohne</option></select></div>
      <div class="field hidden" id="judge-model-field"><span>Judge-Modell</span><input type="text" id="bench-judge-model" placeholder="leer = Standard des CLI" autocomplete="off" spellcheck="false" maxlength="100"></div>
      <div class="hint" id="judge-info"></div>
      <div class="jsrc" id="judge-sources" aria-label="Judge-Quellen"></div>
      <div class="field"><span>Code</span><label class="chk"><input type="checkbox" id="bench-exec" checked>ausführen</label></div>
     </section>
    </div>
    <details class="adv" id="adv">
     <summary><span class="tw" aria-hidden="true">›</span><b>Erweiterte Einstellungen</b><span class="s" id="adv-sum">Modellparameter</span></summary>
     <div class="advbody">
      <div class="pgrid" id="bench-params"></div>
      <div class="advfoot"><button class="iconbtn" id="param-reset">Standardwerte</button><span class="hint">Gleiche Parameter für alle Modelle eines Laufs. Leeres Feld = Wert des Modells.</span></div>
     </div>
    </details>
    <div class="cfgfoot">
     <div class="hint" id="param-note"></div>
     <div class="err" id="bench-error" role="alert"></div>
     <span class="hint mono" id="bench-estimate" style="margin-left:auto"></span>
     <button class="btn primary" id="bench-start" disabled>Benchmark starten</button>
    </div>
   </div>
   <!-- Laufender Benchmark -->
   <div class="panel hidden" id="view-run">
    <div class="ph"><h2>Laufender Benchmark</h2><span class="sub" id="run-phase"></span>
     <span class="right"><button class="btn danger" id="bench-cancel">Abbrechen</button></span></div>
    <div class="pb">
     <div class="progress"><span id="run-bar" style="width:0"></span></div>
     <div class="runhead" id="run-head"></div>
    </div>
    <div class="tbl-wrap" id="run-queue" style="border-top:1px solid var(--line)"></div>
    <div class="grid runsplit">
     <div class="log" id="run-log"></div>
     <div class="pb" id="run-sensors"></div>
    </div>
   </div>
   <!-- Ergebnis -->
   <div class="hidden" id="view-result"><div id="bench-result"></div></div>
  </div>
 </div>
</section>

<!-- ======================= Ollama-Verwaltung ======================= -->
<section id="tab-ollama" class="hidden" role="tabpanel" aria-labelledby="tabbtn-ollama">
 <div class="grid g-adm">
  <div class="grid" style="align-content:start">
   <div class="panel">
    <div class="kpis" id="adm-kpis"></div>
    <div class="pullbar">
     <input type="text" id="pull-name" aria-label="Name des herunterzuladenden Modells" list="pull-suggest" placeholder="Modell herunterladen, z. B. qwen3:8b oder hf.co/nutzer/repo:Q4_K_M" autocomplete="off" spellcheck="false">
     <datalist id="pull-suggest"></datalist>
     <button class="btn primary sm" id="pull-start">Herunterladen</button>
     <button class="btn sm" id="update-all" title="Lädt jedes installierte Modell neu; übertragen wird nur, was sich auf dem Server geändert hat">Alle aktualisieren</button>
     <span class="hint">Namen aus der Ollama-Bibliothek (ollama.com/library) oder von Hugging Face</span>
    </div>
    <div class="err" id="adm-error" role="alert" style="padding:0 14px"></div>
    <div class="toolbar">
     <input type="search" id="adm-filter" placeholder="Modelle filtern" aria-label="Modelle filtern" style="width:220px">
     <span class="hint" id="adm-count" style="margin-left:auto"></span>
     <button class="iconbtn" id="adm-reload" title="Liste neu einlesen">neu einlesen</button>
    </div>
    <div class="tbl-wrap" id="adm-models"><div class="empty">Lade Modelle …</div></div>
   </div>
   <div class="panel hidden" id="adm-pulls-panel">
    <div class="ph"><h2>Downloads</h2><span class="right"><button class="iconbtn" id="pull-clear">Erledigte entfernen</button></span></div>
    <div id="adm-pulls"></div>
   </div>
  </div>
  <div class="panel">
   <div class="ph"><h2>Konfiguration</h2><span class="sub" id="cfg-src"></span><span class="right"><button class="iconbtn" id="cfg-reload">neu lesen</button></span></div>
   <div id="cfg-body"><div class="empty">Lade Konfiguration …</div></div>
  </div>
 </div>
</section>
</main>

<div class="sr-only" id="live" role="status" aria-live="polite"></div>
<aside class="drawer" id="drawer" aria-hidden="true" role="dialog" aria-modal="true" aria-labelledby="drawer-title" inert>
 <div class="ph"><h2 id="drawer-title">Details</h2><span class="right"><button class="iconbtn" id="drawer-close" title="Taste Esc">Schließen</button></span></div>
 <div class="pb" id="drawer-body"></div>
</aside>

<footer id="foot"></footer>

<script>
"use strict";
const TOKEN = document.querySelector('meta[name="llmtop-token"]').content;
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const isNum = v => typeof v === "number" && isFinite(v);
const fx = (v, d = 1, suf = "") => isNum(v) ? v.toFixed(d) + suf : "–";
const tok = v => !isNum(v) ? "–" : v >= 1e6 ? (v / 1e6).toFixed(1) + "M" : v >= 1000 ? (v / 1000).toFixed(1) + "k" : String(Math.round(v));
const bytes = n => { if (!isNum(n)) return "–"; const u = ["B","KiB","MiB","GiB","TiB"]; let i = 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return n.toFixed(1) + " " + u[i]; };
const secs = s => { if (!isNum(s) || s < 0) return "–"; if (s < 10) return s.toFixed(2) + "s"; if (s < 60) return s.toFixed(1) + "s"; const t = Math.round(s), m = Math.floor(t / 60); if (m < 60) return m + "m " + String(t % 60).padStart(2, "0") + "s"; return Math.floor(m / 60) + "h " + String(m % 60).padStart(2, "0") + "m"; };
const dur = s => { if (!isNum(s) || s < 0) return "–"; const t = Math.round(s), m = Math.floor(t / 60); if (m < 1) return t + "s"; if (m < 60) return m + "m " + String(t % 60).padStart(2, "0") + "s"; return Math.floor(m / 60) + "h " + String(m % 60).padStart(2, "0") + "m"; };
const when = iso => { if (!iso) return "–"; const d = new Date(iso); if (isNaN(d)) return "–"; const today = new Date(); const hm = d.toLocaleTimeString("de-DE", {hour: "2-digit", minute: "2-digit"}); return d.toDateString() === today.toDateString() ? hm : d.toLocaleDateString("de-DE", {day: "2-digit", month: "2-digit"}) + " " + hm; };
const whenLong = iso => { if (!iso) return "–"; const d = new Date(iso); return isNaN(d) ? "–" : d.toLocaleString("de-DE", {dateStyle: "medium", timeStyle: "short"}); };
// Farbstufen wie in der TUI
const utilCls = p => !isNum(p) ? "dim" : p > 90 ? "red" : p >= 60 ? "orange" : p >= 30 ? "amber" : "green";
const tempCls = t => !isNum(t) ? "dim" : t >= 85 ? "red" : t >= 70 ? "amber" : "green";
const rateCls = r => !isNum(r) || r <= 0 ? "dim" : r < 10 ? "red" : r < 50 ? "amber" : "green";
// iGPU mit festem Speicherbereich (UMA, ≤ 2 GiB laut sysfs): hohe Belegung ist normal.
const isUma = g => g && g.source === "sysfs" && isNum(g.mem_total) && g.mem_total <= 2048;
const vramCls = g => isUma(g) ? "cyan" : utilCls(g.vram_pct);
const offCls = g => !isNum(g) ? "dim" : g > 55 ? "green" : g >= 45 ? "amber" : "red";
const scoreCls = s => !isNum(s) ? "dim" : s >= .99 ? "green" : s >= .66 ? "amber" : s > 0 ? "orange" : "red";
const qualCls = q => !isNum(q) ? "dim" : q >= 80 ? "green" : q >= 60 ? "amber" : q >= 40 ? "orange" : "red";
const STATUS = {running: "aktiv", completed: "erledigt", cancelled: "abgebrochen", error: "Fehler"};
const STATUS_CLS = {running: "cyan", completed: "green", cancelled: "amber", error: "red"};
const BSTATUS = {completed: "abgeschlossen", aborted: "abgebrochen", running: "unvollständig", failed: "fehlgeschlagen"};
const BSTATUS_CLS = {completed: "green", aborted: "amber", running: "cyan", failed: "red"};
const sym = s => !isNum(s) ? "–" : s >= .99 ? "✓" : s <= 0 ? "✗" : "◐";

const announce = msg => { const el = $("#live"); el.textContent = ""; setTimeout(() => { el.textContent = msg; }, 50); };
const ariaSort = (on, desc) => ` aria-sort="${on ? (desc ? "descending" : "ascending") : "none"}"`;

async function api(path, opts = {}) {
  const init = {headers: {}};
  if (opts.body !== undefined) { init.method = "POST"; init.headers["Content-Type"] = "application/json"; init.headers["X-Llmtop-Token"] = TOKEN; init.body = JSON.stringify(opts.body); }
  const res = await fetch(path, init);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.status + " " + res.statusText);
  return data;
}

// Gleicht neues HTML mit dem bestehenden DOM ab, statt alles neu zu erzeugen: Knöpfe,
// Fokus und Klicks bleiben erhalten, CSS-Übergänge (Balken) laufen.
function morph(el, html) {
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  morphChildren(el, tpl.content);
}
function morphChildren(cur, next) {
  const a = Array.from(cur.childNodes), b = Array.from(next.childNodes);
  b.forEach((n, i) => {
    const o = a[i];
    if (!o) { cur.appendChild(n); return; }
    if (o.nodeType !== n.nodeType || o.nodeName !== n.nodeName) { cur.replaceChild(n, o); return; }
    if (n.nodeType !== 1) { if (o.nodeValue !== n.nodeValue) o.nodeValue = n.nodeValue; return; }
    const focused = o === document.activeElement;
    for (const at of Array.from(o.attributes)) if (!n.hasAttribute(at.name)) o.removeAttribute(at.name);
    for (const at of Array.from(n.attributes)) if (o.getAttribute(at.name) !== at.value && !(focused && at.name === "value")) o.setAttribute(at.name, at.value);
    if (o.tagName === "INPUT") {
      if (o.type === "checkbox" || o.type === "radio") o.checked = n.hasAttribute("checked");
      else if (!focused && n.hasAttribute("value")) o.value = n.getAttribute("value");
    }
    morphChildren(o, n);
  });
  for (let i = a.length - 1; i >= b.length; i--) cur.removeChild(a[i]);
}
Object.defineProperty(Element.prototype, "morphHTML", {set(v) { morph(this, v); }, configurable: true});
function labelFields(root = document) {
  $$(".field", root).forEach(f => { const sp = f.querySelector(":scope>span"), i = f.querySelector("input,select,textarea");
    if (sp && i && !i.getAttribute("aria-label") && f.tagName !== "LABEL") i.setAttribute("aria-label", sp.textContent.trim()); });
}
function meter(label, pct, valText, cls, title) {
  const w = isNum(pct) ? Math.max(0, Math.min(100, pct)) : 0;
  return `<div class="meter"${title ? ` title="${esc(title)}"` : ""}><span class="lbl">${esc(label)}</span>
    <span class="track">[<span class="in"><span class="fill bg-${cls}" style="width:${w}%"></span></span>]</span>
    <span class="val c-${isNum(pct) ? cls : "dim"}">${esc(valText)}</span></div>`;
}
// Liniendiagramm: feste Y-Skala, Raster, Lücken unterbrechen die Linie, keine Balken.
const SERIES_LEN = 120;
const fmtUnit = (v, unit) => unit === "%" ? v.toFixed(0) + " %" : unit === "tok" ? tok(v) : unit === "tok/s" ? v.toFixed(1) + " tok/s"
  : unit === "Wh" ? v.toFixed(v < 1 ? 3 : 2) + " Wh" : v.toFixed(0) + " " + unit;
const axisVal = (v, unit) => unit === "tok" || unit === "tok/s" ? tok(v) : String(+v.toFixed(1));
function lineChart(title, pts, o) {
  // pts: [[x, y|null], …] mit x in [0, o.xmax]
  const W = 240, H = 64, ymax = o.ymax || 1;
  const valid = pts.filter(p => isNum(p[1]));
  const last = valid.length ? valid[valid.length - 1][1] : null;
  const X = x => (Math.max(0, Math.min(x / (o.xmax || 1), 1)) * W).toFixed(1), Y = v => (H - 1 - Math.max(0, Math.min(v / ymax, 1)) * (H - 2)).toFixed(1);
  const segs = []; let cur = [];
  pts.forEach(([x, v]) => { if (isNum(v)) cur.push(X(x) + "," + Y(v)); else if (cur.length) { segs.push(cur); cur = []; } });
  if (cur.length) segs.push(cur);
  const grid = [0.25, 0.5, 0.75].map(f => `<line x1="0" x2="${W}" y1="${(H - 1 - f * (H - 2)).toFixed(1)}" y2="${(H - 1 - f * (H - 2)).toFixed(1)}" stroke="var(--line)" vector-effect="non-scaling-stroke"${f === 0.5 ? "" : ' stroke-dasharray="2 3"'}/>`).join("");
  const lines = segs.map(sg => sg.length === 1 ? `<circle cx="${sg[0].split(",")[0]}" cy="${sg[0].split(",")[1]}" r="1.4" fill="var(--cyan)"/>`
    : `<polyline points="${sg.join(" ")}" fill="none" stroke="var(--cyan)" stroke-width="1.5" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>`).join("");
  const cls = isNum(last) ? (o.cls ? o.cls(last) : "cyan") : "dim";
  const value = isNum(last) ? fmtUnit(last, o.unit) : (o.emptyValue || "n/a");
  const plot = !valid.length && o.empty ? `<div class="nodata">${esc(o.empty)}</div>` : `<div class="plot"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${esc(title)} Verlauf">
      ${grid}<line x1="0" x2="${W}" y1="${H - 0.5}" y2="${H - 0.5}" stroke="var(--line2)" vector-effect="non-scaling-stroke"/>${lines}</svg>
      <div class="ya"><span>${axisVal(ymax, o.unit)}</span><span>${axisVal(ymax / 2, o.unit)}</span><span>0</span></div></div>`;
  return `<div class="chart${valid.length ? "" : " na"}"><div class="ch"><span class="t">${esc(title)}</span><span class="v c-${cls}">${esc(value)}</span></div>
    ${plot}<div class="xa">${o.xlabels.map(l => `<span>${esc(l)}</span>`).join("")}</div></div>`;
}
const SYS_X = ["−2 min", "−1 min", "jetzt"];
function chart(title, values, opts) {
  const vals = values || [], off = SERIES_LEN - vals.length;
  return lineChart(title, vals.map((v, i) => [off + i, v]), Object.assign({xmax: SERIES_LEN - 1, ymax: opts.max, xlabels: SYS_X}, opts));
}
const niceMax = v => { const steps = [1, 2, 5, 10, 20, 50, 100, 150, 200, 300, 400, 500, 750, 1000, 2000, 5000, 10000, 20000, 50000, 100000]; return steps.find(x => x >= v) || Math.ceil(v / 50000) * 50000; };
function renderCharts(st) {
  const s = st.sensors, ser = st.series || {};
  if (!s) { $("#charts").morphHTML = `<div class="empty">Erste Messung läuft …</div>`; return; }
  const has = k => (ser[k] || []).some(isNum);
  const gpus = s.gpus || [], multi = gpus.length > 1;
  const out = [chart("CPU-Last", ser.cpu, {unit: "%", max: 100, cls: utilCls}), chart("RAM", ser.ram, {unit: "%", max: 100, cls: utilCls})];
  if (has("gpu")) out.push(chart(multi ? "GPU-Last (max)" : "GPU-Last", ser.gpu, {unit: "%", max: 100, cls: utilCls}));
  if (has("vram")) out.push(chart(multi ? "VRAM (max)" : "VRAM", ser.vram, {unit: "%", max: 100, cls: utilCls}));
  if (has("cpu_w")) out.push(chart("CPU-Power", ser.cpu_w, {unit: "W", max: niceMax(Math.max(s.cpu.power_limit_w || 0, ...ser.cpu_w.filter(isNum)))}));
  if (has("gpu_w")) { const lim = gpus.reduce((a, g) => a + (g.power_scope !== "cpu" && g.power_limit > 0 ? g.power_limit : 0), 0);
    out.push(chart(multi ? "GPU-Power (Summe)" : "GPU-Power", ser.gpu_w, {unit: "W", max: niceMax(Math.max(lim, ...ser.gpu_w.filter(isNum)))})); }
  if (has("cpu_t")) out.push(chart("CPU-Temperatur", ser.cpu_t, {unit: "°C", max: 100, cls: tempCls}));
  if (has("gpu_t")) out.push(chart(multi ? "GPU-Temperatur (max)" : "GPU-Temperatur", ser.gpu_t, {unit: "°C", max: 100, cls: tempCls}));
  $("#charts").morphHTML = out.join("");
}

/* ---------------- Zustand ---------------- */
const S = {tab: "monitor", status: null, runKey: null, history: [], groups: [], expanded: new Set(), runSort: {col: "finished_at", desc: true}, runSource: "", runFilter: "",
  adm: {models: null, busy: {}, filter: "", sort: {col: "name", desc: false}, pulls: [], config: null, edits: {}, lastLoad: 0, error: ""},
  bench: {options: null, selected: new Set(), profile: "quick", cats: null, view: null, params: null, paramsRendered: false, judge: null, sessions: [], current: null, detail: null,
          sort: {col: "quality", desc: true}, msort: {col: "model", desc: false}, model: null, state: null, lastRunning: false}};

/* ---------------- Tabs ---------------- */
function setTab(t) {
  S.tab = t;
  $$("nav button").forEach(b => { const on = b.dataset.tab === t; b.setAttribute("aria-selected", String(on)); b.tabIndex = on ? 0 : -1; });
  document.body.dataset.tab = t;
  ["monitor", "runs", "bench", "ollama"].forEach(x => $("#tab-" + x).classList.toggle("hidden", x !== t));
  try { localStorage.setItem("llmtop-tab", t); } catch (e) {}
  if (t === "runs") {
    if (S.histEtag) renderRuns(); else $("#run-table").innerHTML = `<div class="empty">Lade Runs …</div>`;
    loadHistory(); setHdr();
  }
  if (t === "bench") { if (!S.bench.options) loadBenchOptions(); loadSessions(); pollBench(); }
  if (t === "ollama") { loadAdmin(); loadPulls(); if (!S.adm.config) loadConfig(); }
}
$$("nav button").forEach(b => b.onclick = () => setTab(b.dataset.tab));
$("nav").addEventListener("keydown", e => {  // Pfeiltasten zwischen den Reitern
  const bs = $$("nav button"), i = bs.indexOf(document.activeElement);
  if (i < 0 || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
  e.preventDefault();
  const j = e.key === "Home" ? 0 : e.key === "End" ? bs.length - 1 : (i + (e.key === "ArrowRight" ? 1 : -1) + bs.length) % bs.length;
  setTab(bs[j].dataset.tab); bs[j].focus();
});
// Klickbare Zeilen, Karten und Sortierköpfe mit Enter/Leertaste auslösen
document.addEventListener("keydown", e => {
  if ((e.key === "Enter" || e.key === " ") && e.target.matches && e.target.matches("tr.click, .srow, th.sort")) { e.preventDefault(); e.target.click(); }
});
function setHdr() { document.documentElement.style.setProperty("--hdr", $("header").offsetHeight + "px"); }
addEventListener("resize", setHdr);
$$("[data-goto]").forEach(b => b.onclick = () => setTab(b.dataset.goto));
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && $("#drawer").classList.contains("open")) return closeDrawer();
  if (e.target.matches("input,select,textarea") || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "1") setTab("monitor"); else if (e.key === "2") setTab("runs"); else if (e.key === "3" || e.key === "b") setTab("bench"); else if (e.key === "4") setTab("ollama");
});
$("#theme").onclick = () => {
  const cur = document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
  const next = cur === "light" ? "dark" : "light";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("llmtop-theme", next); } catch (e) {}
};
try { const t = localStorage.getItem("llmtop-theme"); if (t) document.documentElement.dataset.theme = t; } catch (e) {}

/* ---------------- Drawer ---------------- */
function openDrawer(title, html) {
  const d = $("#drawer"), wasOpen = d.classList.contains("open");
  $("#drawer-title").textContent = title; $("#drawer-body").innerHTML = html; labelFields($("#drawer-body"));
  if (!wasOpen) S.drawerReturn = document.activeElement;
  d.classList.add("open"); d.setAttribute("aria-hidden", "false"); d.inert = false;
  if (!d.contains(document.activeElement)) $("#drawer-close").focus({preventScroll: true});
}
function closeDrawer() {
  const d = $("#drawer"); if (!d.classList.contains("open")) return;
  d.classList.remove("open"); d.setAttribute("aria-hidden", "true"); d.inert = true;
  const back = S.drawerReturn; S.drawerReturn = null;
  if (back && document.contains(back)) back.focus({preventScroll: true});
}
$("#drawer").addEventListener("keydown", e => {  // Tab bleibt im geöffneten Detailfenster
  if (e.key !== "Tab") return;
  const f = $$("button,input,select,textarea,a[href],[tabindex='0']", $("#drawer")).filter(x => !x.disabled && x.offsetParent !== null);
  if (!f.length) return;
  if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
  else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
});
$("#drawer-close").onclick = closeDrawer;

/* ---------------- Monitor ---------------- */
function renderHeader(st) {
  const o = st.ollama || {};
  const oc = o.ok ? (o.error ? "warn" : "ok") : "err";
  $("#st-ollama").innerHTML = `<span class="dot ${oc}"></span>Ollama ${o.ok ? esc(o.version || "") : "nicht erreichbar"}`;
  $("#st-ollama").title = o.error || st.host;
  const c = st.collector || {};
  const cs = c.status || (c.configured ? "konfiguriert" : "nicht konfiguriert");
  $("#st-collector").innerHTML = `<span class="dot ${/aktiv|konfiguriert/.test(cs) && !/nicht/.test(cs) ? "ok" : "warn"}"></span>Collector`;
  $("#st-collector").title = cs;
  $("#st-bench").classList.toggle("hidden", !st.bench_running);
  $("#st-clock").textContent = new Date().toLocaleTimeString("de-DE");
  $("#foot").textContent = `llmtop ${st.version} · ${st.host} · Sensoren 1 s · Ollama 2 s`;
}
function renderSystem(st) {
  const s = st.sensors;
  if (!s) { $("#sys").morphHTML = `<div class="empty">Erste Messung läuft …</div>`; return; }
  const cpu = s.cpu, ram = s.ram;
  $("#cpu-name").textContent = `${cpu.name || "CPU"} · ${cpu.cores || "?"} Kerne`;
  let h = `<div class="block">` + meter("CPU", cpu.pct, isNum(cpu.pct) ? cpu.pct.toFixed(1) + "%" : "n/a", utilCls(cpu.pct));
  let pw = null, ptxt = "n/a";
  if (isNum(cpu.power_w)) { pw = cpu.power_limit_w > 0 ? 100 * cpu.power_w / cpu.power_limit_w : 100 * cpu.power_w / 65; ptxt = cpu.power_w.toFixed(1) + " W"; }
  h += meter("Power", pw, ptxt, utilCls(pw), cpu.power_source);
  h += `<div class="meta">${esc(cpu.power_source || "")}${isNum(cpu.power_limit_w) ? " · Grenze " + cpu.power_limit_w.toFixed(0) + " W" : " · keine Grenze"}</div>`;
  h += `<div class="meter"><span class="lbl">Temp</span><span></span><span class="val c-${tempCls(cpu.temp_c)}">${isNum(cpu.temp_c) ? cpu.temp_c.toFixed(1) + " °C" : "n/a"}</span></div>`;
  if (cpu.temp_source) h += `<div class="meta">${esc(cpu.temp_source)}</div>`;
  h += `</div><div class="block">` + meter("RAM", ram.pct, isNum(ram.pct) ? ram.pct.toFixed(1) + "%" : "n/a", utilCls(ram.pct));
  if (isNum(ram.total_gib)) h += `<div class="meta">${(ram.total_gib - ram.avail_gib).toFixed(1)} / ${ram.total_gib.toFixed(1)} GiB belegt · ${ram.avail_gib.toFixed(1)} GiB frei</div>`;
  h += `</div>`;
  $("#sys").morphHTML = h;
  const gpus = s.gpus || [];
  $("#gpu-count").textContent = gpus.length ? gpus.length + (gpus.length === 1 ? " Gerät" : " Geräte") : "";
  if (!gpus.length) { $("#gpus").morphHTML = `<div class="empty">${esc(s.gpu_error || "keine GPU-Quelle gefunden")}</div>`; return; }
  $("#gpus").morphHTML = gpus.map((g, i) => {
    let b = `<div class="block"><div class="bhead"><span class="c-dim mono">GPU${i}</span><b>${esc(g.name)}</b><span class="src">${esc(g.source || "")}</span></div>`;
    b += meter("Last", g.util, isNum(g.util) ? g.util + "%" : g.asleep ? "schläft" : "n/a", utilCls(g.util));
    if (g.asleep) return b + `<div class="meta">Stromsparmodus · wird nicht geweckt</div></div>`;
    if (isNum(g.mem_total)) b += meter("VRAM", g.vram_pct, isNum(g.vram_pct) ? g.vram_pct.toFixed(1) + "%" : "n/a", vramCls(g),
        isUma(g) ? "fester iGPU-Speicher (UMA); hohe Belegung ist normal" : "") +
      `<div class="meta">${fx(g.mem_used, 0)} / ${fx(g.mem_total, 0)} MiB${isUma(g) ? " · fester iGPU-Bereich" : ""}</div>`;
    if (isNum(g.temp_c)) b += `<div class="meter"><span class="lbl">Temp</span><span></span><span class="val c-${tempCls(g.temp_c)}">${g.temp_c.toFixed(1)} °C</span></div>`;
    if (g.power_scope === "cpu" && isNum(s.cpu.power_w)) return b + `<div class="meta">Leistung als CPU-Power gezählt</div></div>`;
    if (isNum(g.power_watt)) {
      const lim = g.power_limit > 0 ? g.power_limit : null, p = lim ? 100 * g.power_watt / lim : 100 * g.power_watt / 115;
      b += meter("Power", p, g.power_watt.toFixed(1) + " W", utilCls(p)) + `<div class="meta">${lim ? "Grenze " + lim.toFixed(0) + " W" : "keine Grenze"}</div>`;
    }
    return b + `</div>`;
  }).join("");
}
function unloadText(exp) {
  if (!exp) return "Entladezeit unbekannt";
  const s = Math.floor((new Date(exp) - Date.now()) / 1000);
  if (isNaN(s)) return "Entladezeit unbekannt"; if (s < 0) return "wird entladen"; if (s >= 365 * 86400) return "dauerhaft geladen";
  if (s >= 86400) return `entlädt in ${Math.floor(s / 86400)} d ${Math.floor(s % 86400 / 3600)} h`;
  if (s >= 3600) return `entlädt in ${Math.floor(s / 3600)}:${String(Math.floor(s % 3600 / 60)).padStart(2, "0")} h`;
  return `entlädt in ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}
function renderModels(st) {
  const o = st.ollama || {}, sm = (st.strata || {}).models || [];
  $("#ollama-host").textContent = sm.length ? "Ollama und Strata" : st.host;
  const ms = (o.ok ? o.models || [] : []).concat(sm);
  if (!ms.length) {
    $("#ollama-count").textContent = "";
    $("#models").morphHTML = o.ok ? `<div class="empty">Kein Modell geladen (/api/ps ist leer)</div>` : `<div class="empty c-red">Ollama nicht erreichbar${o.error ? ": " + esc(o.error) : ""}</div>`;
    return;
  }
  $("#ollama-count").textContent = ms.length === 1 ? "1 Modell geladen" : ms.length + " Modelle geladen";
  $("#models").morphHTML = ms.map(m => {
    const d = m.details || {}, st_ = m.backend === "strata", size = Math.max(0, m.size || 0), vram = size ? Math.max(0, Math.min(size, m.size_vram || 0)) : 0;
    const gp = size && m.vram_measured !== false ? 100 * vram / size : null;
    // Strata teilt große Modelle absichtlich zwischen VRAM und RAM auf: keine Warnfarbe
    const gc = st_ ? "cyan" : offCls(gp);
    const tags = [d.parameter_size, d.quantization_level, m.context_length ? "ctx " + m.context_length : "", st_ && m.kv ? "KV " + m.kv : ""].filter(Boolean).map(t => `<span class="tag">${esc(t)}</span>`).join("");
    const badge = st_ ? `<span class="tag">Strata${m.state && m.state !== "ready" ? " · " + esc(m.state) : ""}</span>` : "";
    return `<div class="model"><div class="top"><span class="name">${esc(m.name)}</span>${badge}
      ${tags}<span class="unload">${m.expires_at ? esc(unloadText(m.expires_at)) : ""}</span></div>
      <div class="split" title="GPU ${fx(gp, 0)} % · CPU ${fx(isNum(gp) ? 100 - gp : null, 0)} %"><span class="bg-${gc}" style="width:${gp || 0}%"></span><span class="bg-dim" style="width:${isNum(gp) ? 100 - gp : 0}%;opacity:.5"></span></div>
      <div class="legend"><span><i class="bg-${gc}"></i>VRAM ${isNum(gp) ? bytes(vram) + " · " + fx(gp, 0) + " %" : "n/a"}</span><span><i class="bg-dim"></i>RAM ${bytes(size - vram)}</span><span>gesamt ${bytes(size)}</span>${m.size_estimated ? '<span title="Ollama meldet für dieses Modell eine unplausible Größe; VRAM am Prozess gemessen, Gesamtgröße aus der Modelldatei">am Prozess gemessen</span>' : m.vram_measured === false && !st_ ? '<span title="Ollama meldet eine unplausible Größe und der Prozess ist nicht messbar">Angabe von Ollama unplausibel</span>' : ""}</div></div>`;
  }).join("");
}
function ctxCell(r) {
  if (!isNum(r.context_used)) return `<span class="c-dim">–</span>`;
  if (!isNum(r.context_limit)) return tok(r.context_used);
  const p = r.context_pct;
  return `${tok(r.context_used)}<span class="c-dim">/${tok(r.context_limit)}</span><span class="mini"><span class="bg-${utilCls(p)}" style="width:${Math.min(100, p)}%"></span></span>`;
}
/* ---------------- Aktueller Run ---------------- */
// Zeigt nur laufende bzw. gerade beendete Runs (Live-Datei); keine History.
function liveSeconds(r) {
  if (r.status === "running" && r.started_at) return Math.max(0, (Date.now() - new Date(r.started_at)) / 1000);
  return r.total_duration_s;
}
function renderCurrentRun(st) {
  const runs = (st.runs || []).slice().sort((a, b) => (a.status === "running" ? 0 : 1) - (b.status === "running" ? 0 : 1));
  const body = $("#cr-body"), pick = $("#cr-pick");
  if (!runs.length) {
    $("#cr-sub").textContent = ""; pick.morphHTML = "";
    body.morphHTML = `<div class="crempty"><b>Kein aktiver Run</b>Runs erscheinen hier live, sobald Open WebUI, Pi, Hermes, <span class="mono">--chat</span>/<span class="mono">--generate</span> oder der Benchmark eine Anfrage stellt.</div>`;
    return;
  }
  const chosen = runs.find(r => r.track_key === S.runKey);
  if (!chosen) S.runPinned = false;
  // Dem laufenden Run folgen; nur eine eigene Auswahl bleibt stehen, solange es sie gibt.
  if (!chosen || (!S.runPinned && chosen.status !== "running")) S.runKey = runs[0].track_key;
  const r = runs.find(x => x.track_key === S.runKey);
  const nRun = runs.filter(x => x.status === "running").length;
  $("#cr-sub").textContent = nRun ? (nRun === 1 ? "1 aktiv" : nRun + " aktiv") : "beendet";
  pick.morphHTML = runs.length > 1 ? `<div class="seg">${runs.map((x, i) => `<button data-k="${esc(x.track_key)}" aria-pressed="${x.track_key === S.runKey}" title="${esc(x.model)}">${esc(({"open-webui": "WebUI", "ollama-cli": "CLI"})[x.source] || x.source_label.split(/[ /·]/)[0])} ${i + 1}</button>`).join("")}</div>` : "";
  $$("#cr-pick button").forEach(b => b.onclick = () => { S.runKey = b.dataset.k; S.runPinned = true; renderCurrentRun(S.status); });
  const tr = (st.run_series || {})[r.track_key] || {points: []}, P = tr.points || [];
  const t = liveSeconds(r), xmax = Math.max(30, isNum(t) ? t : 0, P.length ? P[P.length - 1].t : 0);
  const rate = isNum(r.rate) ? r.rate : [...P].reverse().map(p => p.rate).find(isNum);
  const energyWh = isNum(r.energy_j) ? r.energy_j / 3600 : tr.energy_wh;
  const ctx = isNum(r.context_pct) ? `${tok(r.context_used)}<small>/ ${tok(r.context_limit)}</small>` : isNum(r.context_used) ? tok(r.context_used) : "–";
  const kp = [["Laufzeit", dur(t)], ["TTFT", secs(r.first_token_duration_s)], ["Prompt", tok(r.prompt_tokens)], ["Ausgabe", (r.tokens_estimated ? "~" : "") + tok(r.output_tokens)],
    ["Tok/s", `<span class="c-${rateCls(rate)}">${r.tokens_estimated && isNum(rate) ? "~" : ""}${fx(rate, 1)}</span>`], ["Kontext", ctx + (isNum(r.context_pct) ? `<span class="bar1" title="${r.context_pct.toFixed(0)} %"><span class="bg-${utilCls(r.context_pct)}" style="width:${Math.min(100, r.context_pct)}%"></span></span>` : "")],
    ["Energie", isNum(energyWh) && energyWh > 0 ? energyWh.toFixed(energyWh < 1 ? 3 : 2) + "<small>Wh" + (isNum(r.energy_j) ? "" : " ~") + "</small>" : "–"]];
  const xl = ["0 s", dur(xmax / 2), dur(xmax)];
  const series = k => P.map(p => [p.t, p[k]]);
  const outMax = niceMax(Math.max(1, ...P.map(p => p.out).filter(isNum), r.output_tokens || 0));
  const rateMax = niceMax(Math.max(10, ...P.map(p => p.rate).filter(isNum)));
  const pw = P.map(p => [p.t, isNum(p.gpu_w) || isNum(p.cpu_w) ? (p.gpu_w || 0) + (p.cpu_w || 0) : null]);
  const noTok = "Quelle meldet Tokens erst am Ende";
  const charts = [
    lineChart("Ausgabe-Tokens", series("out"), {xmax, ymax: outMax, unit: "tok", xlabels: xl, empty: noTok}),
    lineChart("Tok/s", series("rate"), {xmax, ymax: rateMax, unit: "tok/s", xlabels: xl, cls: rateCls, empty: noTok, emptyValue: isNum(rate) ? fmtUnit(rate, "tok/s") : "n/a"}),
    lineChart("GPU-Last", series("gpu"), {xmax, ymax: 100, unit: "%", xlabels: xl, cls: utilCls, empty: "keine GPU-Quelle"}),
    lineChart("Leistung GPU+CPU", pw, {xmax, ymax: niceMax(Math.max(10, ...pw.map(p => p[1]).filter(isNum))), unit: "W", xlabels: xl, empty: "keine Powerquelle"}),
  ];
  body.morphHTML = `<div class="crhead"><span class="name">${esc(r.model)}</span><span class="c-dim">${esc(r.source_label)}${r.identity ? " · " + esc(r.identity) : ""}</span>
      <span class="pill c-${STATUS_CLS[r.status] || "dim"}" style="margin-left:auto">${esc(STATUS[r.status] || r.status)}</span></div>
    <div class="crkpis">${kp.map(([k, v]) => `<div><div class="k">${k}</div><div class="v">${v}</div></div>`).join("")}</div>
    <div class="charts">${charts.join("")}</div>`;
}
function bindRunRows(sel, runs) { $$(sel + " tr.click").forEach(tr => tr.onclick = () => showRun(runs[+tr.dataset.i])); }
const RUN_FIELDS = [["source_label", "Quelle"], ["model", "Modell"], ["provider", "Provider"], ["status", "Status", v => STATUS[v] || v], ["identity", "Kennung"],
  ["started_at", "Start", whenLong], ["finished_at", "Ende", whenLong], ["prompt_tokens", "Prompt-Tokens", tok], ["output_tokens", "Ausgabe-Tokens", tok],
  ["total_tokens", "Tokens gesamt", tok], ["context_used", "Kontext", tok], ["context_limit", "Kontextgrenze", tok],
  ["rate", "Tok/s", v => fx(v, 1)], ["prefill_rate", "Prefill Tok/s", v => fx(v, 0)], ["prompt_eval_duration_s", "Prefill", secs],
  ["first_token_duration_s", "TTFT", secs], ["load_duration_s", "Laden", secs], ["eval_duration_s", "Decode", secs],
  ["total_duration_s", "Dauer", secs], ["energy_j", "Energie", v => isNum(v) ? v.toFixed(0) + " J · " + (v / 3600).toFixed(3) + " Wh" : "–"],
  ["j_per_1k_out", "J / 1k Ausgabe", v => fx(v, 0)], ["compactions", "Kompaktierungen"], ["run_kind", "Run-Art"], ["platform", "Plattform"], ["error", "Fehler"]];
function showRun(r) {
  if (!r) return;
  const rows = RUN_FIELDS.filter(([k]) => r[k] !== undefined && r[k] !== null && r[k] !== "")
    .map(([k, l, f]) => `<dt>${esc(l)}</dt><dd>${esc(f ? f(r[k]) : r[k])}</dd>`).join("");
  let extra = "";
  const srcs = (r.energy || {}).sources;
  if (Array.isArray(srcs) && srcs.length) extra = `<h3 class="c-cyan" style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;margin:16px 0 6px">Energiequellen</h3><dl class="kv">` +
    srcs.map(s => `<dt>${esc(s.source || "?")}</dt><dd>${fx(s.energy_j, 1, " J")} ${esc(s.scope || "")}</dd>`).join("") + `</dl>`;
  openDrawer("Run-Details", `<dl class="kv">${rows}</dl>${extra}`);
}

/* ---------------- Spaltenerklärungen (Hover) ---------------- */
const tip = (map, k) => map[k] ? ` title="${esc(map[k])}"` : "";
const HELP_RUN = {
  finished_at: "Zeitpunkt, an dem der Run endete (bei Gruppen: der neueste Run)",
  source_label: "Woher der Run stammt: Open WebUI, Pi, Hermes, Ollama-CLI oder Benchmark",
  model: "Modell, das die Anfrage beantwortet hat; ×N = Zahl der Runs in der Gruppe",
  status: "Ergebnis des Runs: erledigt, abgebrochen oder Fehler",
  total_tokens: "Prompt- plus Ausgabetoken des Runs",
  prompt_tokens: "Token der Eingabe (Prompt samt Verlauf), die das Modell verarbeitet hat",
  output_tokens: "Token, die das Modell erzeugt hat (inkl. Denkblock)",
  context_used: "Belegter Kontext (Prompt- plus Ausgabetoken) im Verhältnis zum Kontextlimit des Modells",
  rate: "Erzeugungsgeschwindigkeit: Ausgabetoken pro Sekunde reiner Generierzeit (ohne Laden und Prompt-Verarbeitung)",
  prefill_rate: "Prompt-Verarbeitung: Eingabetoken pro Sekunde, bevor das erste Token entsteht",
  first_token_duration_s: "TTFT: Zeit von der Anfrage bis zum ersten erzeugten Token, inkl. Laden des Modells und Prompt-Verarbeitung",
  total_duration_s: "Gesamtdauer des Runs vom Start bis zum Ende der Antwort",
  energy_j: "Gemessene Energie während des Runs (CPU+GPU, soweit messbar); nur bei lokalen Modellen"};
const HELP_BENCH = {
  model: "Modell mit Parameterzahl und Quantisierung",
  quality: "Qualität 0–100: gleich gewichtetes Mittel der Kategorie-Scores; jede Aufgabe zählt mit Teilpunkten (n/a-Aufgaben nicht)",
  sd: "Streuung der Qualität über die Wiederholungen (Standardabweichung); nur bei mehreren Wiederholungen",
  judge: "Mittlere Bewertung der offenen Aufgaben durch den Judge; getrennt von der Qualität und nicht in sie eingerechnet",
  tps: "Erzeugungsgeschwindigkeit: Median der Ausgabetoken pro Sekunde über alle Aufgaben",
  ttft: "TTFT: Median der Zeit bis zum ersten Token (Modell ist dann bereits geladen); nur Messungen ohne Prompt-Cache",
  voll: "Anteil der Aufgaben mit voller Punktzahl",
  prefill: "Prompt-Verarbeitung: Median der Eingabetoken pro Sekunde; nur Messungen ohne Prompt-Cache",
  load: "Ladezeit des Modells im Kaltstart (Modell vorher entladen)",
  j1k: "Energie je 1000 Ausgabetoken in Joule (Median); kleiner ist effizienter",
  power: "Mittlere Leistung in Watt während der Aufgaben (Median); GPU, ersatzweise CPU",
  temp: "Höchste gemessene Temperatur in °C (GPU, ersatzweise CPU)",
  vram: "Höchster belegter Grafikspeicher während des Laufs (ohne iGPU neben einer eigenen Karte)",
  gpu: "Anteil des Modells im GPU-Speicher in % (100 = vollständig auf der GPU, weniger = teils im RAM/CPU)",
  qwh: "Qualität je Wattstunde: Qualität geteilt durch die gesamte gemessene Energie; größer ist effizienter"};
const HELP_MODELS = {
  model: "Modellname (Tag)", params: "Parameterzahl des Modells (z. B. 7B = 7 Milliarden)",
  quant: "Quantisierung: Genauigkeit der Gewichte; weniger Bit = kleiner und schneller, aber ungenauer",
  size_bytes: "Dateigröße des Modells auf der Platte; so viel Speicher braucht es mindestens",
  context_length: "Maximale Kontextlänge in Token, die das Modell unterstützt",
  caps: "Fähigkeiten laut Ollama, z. B. Werkzeuge, Denken, Bilder",
  vram: "Passt das Modell in den freien Grafikspeicher? Sonst läuft es teils auf der CPU und deutlich langsamer"};
const HELP_ADM = {
  name: "Modellname (Tag)", family: "Modellfamilie", params: "Parameterzahl des Modells (z. B. 7B = 7 Milliarden)",
  quant: "Quantisierung: Genauigkeit der Gewichte; weniger Bit = kleiner, aber ungenauer",
  size: "Dateigröße auf der Platte", context_length: "Maximale Kontextlänge in Token",
  modified_at: "Zeitpunkt der letzten Änderung bzw. des letzten Downloads",
  loaded: "Ob das Modell gerade im Speicher geladen ist, und bis wann"};

/* ---------------- Gruppierte History (wie TUI) ---------------- */
// Gruppen kommen fertig vom Server (dieselbe Logik wie die TUI-History):
// Open WebUI nach Chat-ID, Pi nach Session, Hermes nach Lineage/Session.
const FIELD_LABEL = {chat_id: "Chat", session_id: "Session", message_id: "Nachricht", lineage_id: "Lineage", source_run_id: "Quell-Run", run_id: "Run"};
const baseModel = m => String(m || "?").replace(/ ×\d+$/, "");
const energyCell = r => isNum(r.energy_j) ? (r.energy_j / 3600).toFixed(3) + " Wh" : "–";
const C = {
  time: ["finished_at", "Zeit", 0, (r, k) => `${k === "group" ? `<span class="caret">${S.expanded.has(r._gid) ? "▾" : "▸"}</span>` : ""}<span class="mono c-dim">${esc(when(r.finished_at))}</span>`],
  source: ["source_label", "Quelle", 0, r => `<span title="${esc(r.source_label)}">${esc(r.source_label)}</span>`],
  model: ["model", "Modell", 0, (r, k) => `<span class="mono">${esc(k === "group" ? baseModel(r.model) : r.model)}</span>${k === "group" ? ` <span class="gcnt">×${r._count}</span>` : ""}`],
  status: ["status", "Status", 0, r => `<span class="c-${STATUS_CLS[r.status] || "dim"}">${esc(STATUS[r.status] || r.status)}</span>`],
  total: ["total_tokens", "Tokens", 1, r => tok(r.total_tokens)],
  prompt: ["prompt_tokens", "Prompt", 1, r => tok(r.prompt_tokens)],
  output: ["output_tokens", "Ausgabe", 1, r => tok(r.output_tokens)],
  ctx: ["context_used", "Kontext", 1, r => ctxCell(r)],
  rate: ["rate", "Tok/s", 1, r => `<span class="c-${rateCls(r.rate)}">${fx(r.rate, 1)}</span>`],
  prefill: ["prefill_rate", "Prefill/s", 1, r => isNum(r.prefill_rate) ? tok(r.prefill_rate) : "–"],
  ttft: ["first_token_duration_s", "TTFT", 1, r => secs(r.first_token_duration_s)],
  dur: ["total_duration_s", "Dauer", 1, r => dur(r.total_duration_s)],
  energy: ["energy_j", "Energie", 1, r => energyCell(r)],
};
const RCOLS = [C.time, C.source, C.model, C.status, C.prompt, C.output, C.ctx, C.rate, C.prefill, C.ttft, C.dur, C.energy];

function renderGroupTable(sel, groups, cols, sort, details = true) {
  const el = $(sel); if (!el) return;
  const head = cols.map(([k, l, n]) => sort
    ? `<th tabindex="0" class="sort${n ? " n" : ""}${k === sort.col ? " active" : ""} col-${k}" data-k="${k}"${tip(HELP_RUN, k)}${ariaSort(k === sort.col, sort.desc)}>${l}${k === sort.col ? (sort.desc ? " ▾" : " ▴") : ""}</th>`
    : `<th class="${n ? "n " : ""}col-${k}"${tip(HELP_RUN, k)}>${l}</th>`).join("") + (details ? `<th></th>` : "");
  const rows = [], refs = [];
  for (const g of groups) {
    const open = S.expanded.has(g.id);
    if (g.grouped) {
      const a = Object.assign({}, g.aggregate, {_gid: g.id, _count: g.count});
      refs.push({g}); rows.push(`<tr tabindex="0" class="click grp${open ? " open" : ""}" data-r="${refs.length - 1}" aria-expanded="${open}">` +
        cols.map(([k, , n, f]) => `<td class="${n ? "n " : ""}col-${k}">${f(a, "group")}</td>`).join("") +
        (details ? `<td class="n"><button class="iconbtn gd" title="Gruppendetails">Details</button></td>` : "") + `</tr>`);
      if (!open) continue;
    }
    for (const r of g.runs) {
      refs.push({r}); rows.push(`<tr tabindex="0" class="click${g.grouped ? " child" : ""}" data-r="${refs.length - 1}">` +
        cols.map(([k, , n, f]) => `<td class="${n ? "n " : ""}col-${k}">${f(r, "run")}</td>`).join("") + (details ? `<td></td>` : "") + `</tr>`);
    }
  }
  el.morphHTML = `<table><thead><tr>${head}</tr></thead><tbody>${rows.join("")}</tbody></table>`;
  $$(sel + " tbody tr").forEach(tr => tr.onclick = e => {
    const ref = refs[+tr.dataset.r];
    if (ref.r) return showRun(ref.r);
    if (e.target.closest(".gd")) return showGroup(ref.g);
    S.expanded.has(ref.g.id) ? S.expanded.delete(ref.g.id) : S.expanded.add(ref.g.id);
    if (S.tab === "runs") renderRuns();
  });
  if (sort) $$(sel + " th.sort").forEach(th => th.onclick = () => { const k = th.dataset.k; S.runSort = {col: k, desc: S.runSort.col === k ? !S.runSort.desc : true}; renderRuns(); });
}

function tokenChart(runs) {
  const rs = runs.slice().reverse().filter(r => isNum(r.prompt_tokens) || isNum(r.output_tokens));
  if (rs.length < 1) return "";
  const max = Math.max(...rs.map(r => (r.prompt_tokens || 0) + (r.output_tokens || 0)), 1);
  const W = 400, H = 110, bw = Math.max(2, Math.min(28, (W - 4) / rs.length - 3));
  const step = (W - 4) / rs.length;
  const bars = rs.map((r, i) => {
    const p = (r.prompt_tokens || 0) / max * (H - 14), o = (r.output_tokens || 0) / max * (H - 14), x = 2 + i * step + (step - bw) / 2;
    return `<g><title>${esc(when(r.finished_at))} · Prompt ${tok(r.prompt_tokens)} · Ausgabe ${tok(r.output_tokens)}</title>
      <rect x="${x.toFixed(1)}" y="${(H - p - o).toFixed(1)}" width="${bw.toFixed(1)}" height="${o.toFixed(1)}" fill="var(--cyan)"/>
      <rect x="${x.toFixed(1)}" y="${(H - p).toFixed(1)}" width="${bw.toFixed(1)}" height="${p.toFixed(1)}" fill="var(--cyan)" opacity=".35"/></g>`;
  }).join("");
  return `<h3 class="dh">Tokens je Run</h3>
    <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block" role="img" aria-label="Tokens je Run, älteste links">
      <line x1="0" y1="${H - 0.5}" x2="${W}" y2="${H - 0.5}" stroke="var(--line2)"/>${bars}</svg>
    <div class="legend" style="margin-top:6px"><span><i class="bg-cyan" style="opacity:.35"></i>Prompt</span><span><i class="bg-cyan"></i>Ausgabe</span><span>max ${tok(max)} · älteste links</span></div>`;
}
function showGroup(g) {
  const a = g.aggregate, rs = g.runs;
  const starts = rs.map(r => r.started_at || r.finished_at).filter(Boolean).sort();
  const models = [...new Set(rs.map(r => r.model))];
  const statuses = {}; rs.forEach(r => statuses[r.status] = (statuses[r.status] || 0) + 1);
  const durs = rs.map(r => r.total_duration_s).filter(isNum);
  const kv = [["Quelle", a.source_label], [FIELD_LABEL[g.field] || g.field, a.identity], ["Runs", g.count],
    ["Status", Object.entries(statuses).map(([k, n]) => `${STATUS[k] || k} ${n}`).join(" · ")],
    ["Modelle", models.join(", ")], ["Erster Start", whenLong(starts[0])], ["Letztes Ende", whenLong(a.finished_at)],
    ["Tokens gesamt", tok(a.group_tokens)], ["Letzter Kontext", isNum(a.context_used) ? tok(a.context_used) + (isNum(a.context_limit) ? " / " + tok(a.context_limit) : "") : "–"],
    ["Letzte Tok/s", fx(a.rate, 1)], ["Dauer gesamt", durs.length ? dur(durs.reduce((x, y) => x + y, 0)) : "–"],
    ["Energie gesamt", isNum(a.energy_j) ? (a.energy_j / 3600).toFixed(3) + " Wh" : "–"], ["Kompaktierungen", a.compactions || 0]];
  openDrawer("Gruppe · " + (a.identity || ""), `<dl class="kv">${kv.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>${tokenChart(rs)}
    <h3 class="dh">Runs</h3><div class="tbl-wrap"><table><thead><tr><th>Zeit</th><th>Status</th><th class="n">Tokens</th><th class="n">Tok/s</th><th class="n">Dauer</th></tr></thead><tbody>
    ${rs.map((r, i) => `<tr tabindex="0" class="click" data-i="${i}"><td class="mono c-dim">${esc(when(r.finished_at))}</td><td class="c-${STATUS_CLS[r.status] || "dim"}">${esc(STATUS[r.status] || r.status)}</td>
      <td class="n">${tok(r.total_tokens)}</td><td class="n c-${rateCls(r.rate)}">${fx(r.rate, 1)}</td><td class="n">${dur(r.total_duration_s)}</td></tr>`).join("")}</tbody></table></div>`);
  $$("#drawer-body tr.click").forEach(tr => tr.onclick = () => showRun(rs[+tr.dataset.i]));
}

/* ---------------- Runs-Tab ---------------- */
// Gruppe auf die passenden Runs verkleinern: Werte des neuesten Runs, Dauer, Energie,
// Kompaktierungen und Tokens als Summe (wie auf dem Server für ganze Gruppen).
function regroup(g, runs) {
  const total = k => { const v = runs.map(r => r[k]).filter(isNum); return v.length ? v.reduce((a, b) => a + b, 0) : null; };
  const aggregate = Object.assign({}, runs[0], {source_label: g.aggregate.source_label, identity: g.aggregate.identity,
    total_duration_s: total("total_duration_s"), energy_j: total("energy_j"), compactions: total("compactions") || 0, group_tokens: total("total_tokens")});
  return Object.assign({}, g, {runs, count: runs.length, aggregate});
}
function filteredGroups() {
  const f = S.runFilter.toLowerCase();
  const groups = S.groups.map(g => {
    if (S.runSource && g.aggregate.source !== S.runSource) return null;
    if (!f) return g;
    const runs = g.runs.filter(r => String(r.model || "").toLowerCase().includes(f));
    return runs.length === g.runs.length ? g : runs.length ? regroup(g, runs) : null;
  }).filter(Boolean);
  // Gruppen werden wie in der TUI nach den Werten ihres neuesten Runs sortiert.
  const {col, desc} = S.runSort, v = g => g.grouped ? g.aggregate[col] : g.runs[0][col];
  const has = groups.filter(g => v(g) != null), miss = groups.filter(g => v(g) == null);
  has.sort((a, b) => { const x = v(a), y = v(b); const c = isNum(x) && isNum(y) ? x - y : String(x).localeCompare(String(y), "de"); return desc ? -c : c; });
  return has.concat(miss);
}
function renderRuns() {
  const all = S.history;
  const srcs = [...new Set(all.map(r => r.source))];
  $("#run-sources").morphHTML = [["", "Alle"], ...srcs.map(s => [s, (all.find(r => r.source === s) || {}).source_label?.split("/")[0] || s])]
    .map(([v, l]) => `<button data-v="${esc(v)}" aria-pressed="${S.runSource === v}">${esc(l)}</button>`).join("");
  $$("#run-sources button").forEach(b => b.onclick = () => { S.runSource = b.dataset.v; renderRuns(); });
  const groups = filteredGroups(), rs = groups.flatMap(g => g.runs);
  const rates = rs.map(r => r.rate).filter(isNum).sort((a, b) => a - b);
  const med = rates.length ? rates[Math.floor(rates.length / 2)] : null;
  const toks = rs.reduce((a, r) => a + (isNum(r.total_tokens) ? r.total_tokens : 0), 0);
  const ej = rs.map(r => r.energy_j).filter(isNum), wh = ej.reduce((a, b) => a + b, 0) / 3600;
  const ttfts = rs.map(r => r.first_token_duration_s).filter(isNum).sort((a, b) => a - b);
  const nGroups = groups.filter(g => g.grouped).length;
  $("#run-kpis").morphHTML = [["Runs", rs.length, nGroups ? `in ${nGroups} ${nGroups === 1 ? "Gruppe" : "Gruppen"}` : ""], ["Tokens", tok(toks), ""], ["Median Tok/s", fx(med, 1), ""],
    ["Median TTFT", ttfts.length ? secs(ttfts[Math.floor(ttfts.length / 2)]) : "–", ""], ["Energie", ej.length ? wh.toFixed(2) : "–", ej.length ? "Wh · " + ej.length + " Runs" : ""]]
    .map(([k, v, s]) => `<div class="kpi"><div class="k">${k}</div><div class="v">${v}${s ? `<small>${s}</small>` : ""}</div></div>`).join("");
  $("#run-count").textContent = `${rs.length} von ${all.length} Runs`;
  $("#grp-toggle").textContent = groups.some(g => g.grouped && S.expanded.has(g.id)) ? "alle zuklappen" : "alle aufklappen";
  if (!groups.length) { $("#run-table").morphHTML = `<div class="empty">Keine Runs${all.length ? " für diesen Filter" : " in der History"}.</div>`; return; }
  renderGroupTable("#run-table", groups, RCOLS, S.runSort);
}
$("#run-filter").oninput = e => { S.runFilter = e.target.value; renderRuns(); };
$("#grp-toggle").onclick = () => {
  const gs = filteredGroups().filter(g => g.grouped);
  if (gs.some(g => S.expanded.has(g.id))) gs.forEach(g => S.expanded.delete(g.id)); else gs.forEach(g => S.expanded.add(g.id));
  renderRuns();
};
async function loadHistory() {
  S.histAt = Date.now();
  let res;
  try { res = await fetch("/api/history?limit=2000&group=1", {cache: "no-store", headers: S.histEtag ? {"If-None-Match": S.histEtag} : {}}); } catch (e) { return; }
  if (res.status === 304 || !res.ok) return;  // unverändert: nichts neu zeichnen
  const data = await res.json().catch(() => null); if (!data) return;
  S.histEtag = res.headers.get("ETag"); S.groups = data.groups || [];
  S.history = S.groups.flatMap(g => g.runs);
  if (S.tab === "runs") renderRuns();
}

/* ---------------- Benchmark ---------------- */
// Drei Ansichten im Hauptbereich: Neuer Lauf, laufender Benchmark, Ergebnis.
const PARAMS = [["temperature", "temperature", "0.05"], ["top_p", "top_p", "0.05"], ["top_k", "top_k", "1"], ["min_p", "min_p", "0.01"],
  ["repeat_penalty", "repeat_penalty", "0.05"], ["seed", "seed", "1"], ["num_ctx", "num_ctx", "256"],
  ["num_predict", "num_predict", "1"], ["keep_alive", "keep_alive", null], ["think", "think", null]];
const PARAM_HELP = {temperature: "Zufälligkeit der Ausgabe", top_p: "Nucleus-Sampling", top_k: "Kandidaten je Schritt", min_p: "Mindestwahrscheinlichkeit",
  repeat_penalty: "Strafe für Wiederholungen", seed: "Startwert für reproduzierbare Ausgaben", num_ctx: "Kontextfenster in Token",
  num_predict: "Ausgabe-Limit für alle Aufgaben; leer = Wert je Aufgabe", keep_alive: "Verweildauer im Speicher, z. B. 10m, 1h, 0, -1",
  think: "Denkmodus: auto = Modellstandard, aus unterdrückt den Denkblock (spart Ausgabe-Limit), an erzwingt ihn; bei Denkmodellen zusammen mit einem höheren num_predict nutzen"};
function setView(v) {
  S.bench.view = v; document.body.dataset.bench = v;
  ["new", "run", "result"].forEach(x => $("#view-" + x).classList.toggle("hidden", x !== v));
  $$("#sessions .srow").forEach(r => r.classList.toggle("sel", v === "result" && r.dataset.id === S.bench.current));
  $("#side-run").classList.toggle("sel", v === "run");
  $("#nav-new").disabled = v === "new";
}
$("#side-toggle").onclick = () => { const on = $(".side").classList.toggle("show"); $("#side-toggle").textContent = on ? "ausblenden" : "anzeigen"; $("#side-toggle").setAttribute("aria-expanded", String(on)); };
$("#nav-new").onclick = async () => { setView("new"); if (!S.bench.options) await loadBenchOptions(); };
function catList() { return S.bench.cats ?? Object.keys((S.bench.options || {}).categories || {}); }
function benchTasks() {
  const o = S.bench.options; if (!o) return 0;
  const per = o.profiles[S.bench.profile].per_category;
  return catList().reduce((a, c) => a + (per[c] || 0), 0);
}
function paramDefaults() {
  const d = S.bench.options.defaults, o = {};
  PARAMS.forEach(([k]) => o[k] = k === "keep_alive" ? d.keep_alive : (d.options[k] ?? ""));
  o.num_predict = "";
  return o;
}
function renderParams() {
  const o = S.bench.options, lim = o.limits, d = paramDefaults();
  if (!S.bench.params) S.bench.params = paramDefaults();
  $("#bench-params").innerHTML = PARAMS.map(([k, l, step]) => {
    if (k === "think") {
      const v = String(S.bench.params.think ?? "");
      const opts = [["", "auto (Modellstandard)"], ["an", "an"], ["aus", "aus"]]
        .map(([val, t]) => `<option value="${val}"${v === val ? " selected" : ""}>${t}</option>`).join("");
      return `<label class="field" data-k="think" title="${esc(PARAM_HELP.think)}"><span class="mono" style="font-size:12px">think</span><select data-k="think">${opts}</select></label>`;
    }
    const L = k === "num_predict" ? o.num_predict_limits : lim[k];
    const ph = k === "num_predict" ? "je Aufgabe" : k === "keep_alive" ? d.keep_alive : "Modellstandard";
    const attrs = k === "keep_alive" ? `type="text" placeholder="${esc(ph)}" spellcheck="false"` : `type="number" step="${step}" min="${L[0]}" max="${L[1]}" placeholder="${esc(ph)}"`;
    const help = PARAM_HELP[k] + (L ? ` · ${L[0]}–${L[1]}` : "") + (k === "num_predict" ? ` · Katalog: ${o.task_num_predict.join("/")}` : "");
    return `<label class="field" data-k="${k}" title="${esc(help)}"><span class="mono" style="font-size:12px">${esc(l)}</span><input ${attrs} data-k="${k}" value="${esc(S.bench.params[k] ?? "")}"></label>`;
  }).join("");
  $$("#bench-params input, #bench-params select").forEach(i => i.oninput = () => { S.bench.params[i.dataset.k] = i.value; updateParamState(); });
  updateParamState();
}
function paramPayload() {
  const out = {};
  PARAMS.forEach(([k]) => { const v = String(S.bench.params[k] ?? "").trim(); out[k] = v === "" ? null : (k === "keep_alive" || k === "think" ? v : Number(v)); });
  return out;
}
function changedParams() { const d = paramDefaults(); return PARAMS.map(([k]) => k).filter(k => String(S.bench.params[k] ?? "").trim() !== String(d[k] ?? "")); }
function updateParamState() {
  if (!S.bench.options || !S.bench.params) return;
  const ch = changedParams();
  $$("#bench-params .field").forEach(f => f.classList.toggle("changed", ch.includes(f.dataset.k)));
  const notes = [];
  if (ch.length) notes.push("Angepasste Parameter ergeben eine eigene Suite-ID – verglichen wird nur mit Sitzungen gleicher Einstellungen.");
  const ctx = Number(S.bench.params.num_ctx);
  if (ctx) {
    const small = (S.bench.options.models || []).filter(m => S.bench.selected.has(m.key) && isNum(m.context_length) && m.context_length < ctx);
    if (small.length) notes.push(`num_ctx ${ctx} überschreitet die Kontextlänge von ${small.map(m => m.model).join(", ")}.`);
    const need = S.bench.options.profiles[S.bench.profile].long_context;
    if (need && ctx < need && ch.includes("num_ctx") && catList().includes("langkontext")) notes.push(`Langkontext-Aufgaben nutzen unabhängig davon ${need.toLocaleString("de-DE")} Token Kontext.`);
  }
  $("#param-note").textContent = notes.join(" ");
  const sum = $("#adv-sum");
  sum.textContent = ch.length ? `${ch.length} angepasst · ${ch.map(k => `${k} ${String(S.bench.params[k]).trim() || "Modell"}`).join(" · ")}`
    : "Modellparameter · Standardwerte";
  sum.classList.toggle("on", ch.length > 0);
}
$("#adv").addEventListener("toggle", () => { try { localStorage.setItem("llmtop-adv", $("#adv").open ? "1" : "0"); } catch (e) {} });
try { if (localStorage.getItem("llmtop-adv") === "1") $("#adv").open = true; } catch (e) {}
$("#param-reset").onclick = () => { S.bench.params = paramDefaults(); renderParams(); };
const MODEL_COLS = [["model", "Modell"], ["vram", "VRAM"], ["params", "Parameter"], ["quant", "Quant."], ["size_bytes", "Größe", "n"],
  ["context_length", "Kontext max.", "n"], ["caps", "Fähigkeiten"]];
function paramCount(p) { const m = /([\d.]+)\s*([KMBT]?)/i.exec(p || ""); return m ? parseFloat(m[1]) * ({K: 1e3, M: 1e6, B: 1e9, T: 1e12}[m[2].toUpperCase()] || 1) : null; }
function modelSortKey(m, col) {
  if (col === "params") return paramCount(m.params);
  if (col === "caps") return (m.capabilities || []).filter(c => c !== "completion").join(",");
  if (col === "vram") return m.hint ? (/passt/.test(m.hint) ? 0 : 1) : 2;
  return m[col];
}
function renderModelTable() {
  const filter = S.bench.backend || "all";
  const all = ((S.bench.options || {}).models || []).filter(m => filter === "all" || m.backend === filter), sort = S.bench.msort;
  const ms = all.slice().sort((a, b) => {
    const x = modelSortKey(a, sort.col), y = modelSortKey(b, sort.col);
    if (x == null || x === "") return y == null || y === "" ? 0 : 1;   // leere Werte immer ans Ende
    if (y == null || y === "") return -1;
    const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), "de", {numeric: true});
    return (sort.desc ? -c : c) || String(a.model).localeCompare(String(b.model), "de", {numeric: true});
  });
  if (!ms.length) {
    const bs = (S.bench.options || {}).backends || {};
    const note = filter === "strata" ? (bs.strata || {}).notice : filter === "ollama" ? null : (bs.strata || {}).notice;
    $("#bench-models").morphHTML = `<div class="empty">${esc(filter === "strata" ? note || "Keine Strata-Modelle gefunden." : "Keine Modelle gefunden. Läuft Ollama?" + (note ? " " + note : ""))}</div>`;
    return;
  }
  const caps = m => (m.capabilities || []).filter(c => c !== "completion").map(c => `<span class="cap">${esc(c)}</span>`).join("") || `<span class="c-dim">–</span>`;
  $("#bench-models").morphHTML = `<table><thead><tr><th style="width:30px"></th>${MODEL_COLS.map(([k, l, c]) => `<th tabindex="0" class="sort${c ? " " + c : ""}${sort.col === k ? " active" : ""}" data-k="${k}"${tip(HELP_MODELS, k)} aria-sort="${sort.col === k ? (sort.desc ? "descending" : "ascending") : "none"}">${l}${sort.col === k ? (sort.desc ? " ↓" : " ↑") : ""}</th>`).join("")}</tr></thead><tbody>` +
    ms.map((m, i) => `<tr tabindex="0" class="click${S.bench.selected.has(m.key) ? " sel" : " off"}" data-i="${i}"${m.embedding_only ? ' aria-disabled="true" title="reines Embedding-Modell – nicht testbar"' : ""}><td><input type="checkbox" aria-label="${esc(m.model)} auswählen" ${S.bench.selected.has(m.key) ? "checked" : ""}${m.embedding_only ? " disabled" : ""}></td>
      <td class="mono">${esc(m.model)}${m.backend === "strata" ? ' <span class="pill c-cyan" title="Strata-Server (OpenAI-kompatibel)">Strata</span>' : ""}</td>
      <td class="hintcell ${/passt|läuft/.test(m.hint || "") ? "c-green" : m.hint ? "c-amber" : "c-dim"}" title="${esc(m.hint || "")}">${esc((m.hint || "–").replace(/^wird beim Lauf gestartet.*/, "Modellwechsel nötig").replace(/^nur Embedding.*/, "nur Embedding"))}</td><td class="mono">${esc(m.params || "–")}</td><td class="mono qcell" title="${esc(m.quant || "")}">${esc(m.quant || "–")}</td>
      <td class="n">${bytes(m.size_bytes)}</td><td class="n">${isNum(m.context_length) ? tok(m.context_length) : "–"}</td><td class="wrap">${caps(m)}</td></tr>`).join("") + `</tbody></table>`;
  $$("#bench-models th.sort").forEach(th => th.onclick = () => { const k = th.dataset.k; S.bench.msort = {col: k, desc: sort.col === k ? !sort.desc : ["size_bytes", "context_length"].includes(k)}; renderModelTable(); });
  $$("#bench-models tbody tr").forEach(tr => tr.onclick = () => {
    if (ms[+tr.dataset.i].embedding_only) { $("#bench-error").textContent = ms[+tr.dataset.i].model + " ist ein reines Embedding-Modell und nicht testbar."; return; }
    const m = ms[+tr.dataset.i].key;
    S.bench.selected.has(m) ? S.bench.selected.delete(m) : S.bench.selected.add(m);
    renderBenchForm();
  });
}
function applyPreset(name) {
  const o = S.bench.options, p = ((o || {}).presets || {})[name]; if (!p) return;
  S.bench.profile = p.profile;
  S.bench.cats = p.categories && p.categories.length ? [...p.categories] : null;
  $("#bench-repeat").value = p.repeat; $("#bench-cooldown").value = p.cooldown;
  const params = paramDefaults();
  Object.entries(p.settings || {}).forEach(([k, v]) => { params[k] = v === null ? "" : v === true ? "an" : v === false ? "aus" : String(v); });
  S.bench.params = params;
  renderParams(); renderBenchForm();
  $("#preset-info").textContent = `${p.label}: ${p.info}`;
  if (changedParams().length) $("#adv").open = true;
}
function renderPresetSelect() {
  const sel = $("#bench-preset"), presets = (S.bench.options || {}).presets || {};
  sel.innerHTML = `<option value="">Preset laden …</option>` + Object.entries(presets).map(([k, p]) => `<option value="${esc(k)}">${esc(p.label)}</option>`).join("");
}
$("#bench-preset").onchange = e => { const v = e.target.value; e.target.value = ""; if (v) applyPreset(v); };
function renderBenchForm() {
  const o = S.bench.options; if (!o) return;
  renderModelTable();
  if (!$("#bench-preset").options.length || $("#bench-preset").options.length - 1 !== Object.keys(o.presets || {}).length) renderPresetSelect();
  const per = o.profiles[S.bench.profile].per_category, cats = catList();
  $("#bench-cats").innerHTML = Object.entries(o.categories).map(([k, l]) => per[k] ? `<label class="chk"><input type="checkbox" data-k="${k}" ${cats.includes(k) ? "checked" : ""}>${esc(l)}<span class="cnt">${per[k]}</span></label>`
    : `<label class="chk none" title="Im Profil ${esc(S.bench.profile)} gibt es hierfür keine Aufgabe"><input type="checkbox" disabled>${esc(l)}<span class="cnt">0</span></label>`).join("");
  $$("#bench-cats input").forEach(inp => inp.onchange = () => { const off = catList().filter(k => !per[k]);  // Auswahl für andere Profile behalten
    S.bench.cats = $$("#bench-cats input").filter(x => x.checked).map(x => x.dataset.k).concat(off); renderBenchForm(); });
  $$("#bench-profile button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.v === S.bench.profile)));
  renderJudge();
  if (!S.bench.paramsRendered) { renderParams(); S.bench.paramsRendered = true; } else updateParamState();
  updateBenchSummary();
}
const JUDGE_ST = {ready: "bereit", missing: "nicht gefunden", broken: "defekt", not_logged_in: "nicht angemeldet"};
const judgeSources = () => (S.bench.options || {}).judges || [];
const isCliJudge = v => judgeSources().some(s => s.id === v);
function renderJudge() {
  const o = S.bench.options; if (!o) return;
  const sel = $("#bench-judge"), jv = S.bench.judge ?? sel.value, srcs = judgeSources();
  const spec = n => srcs.some(s => s.id === n.split(":")[0].toLowerCase()) ? "ollama:" + n : n;
  sel.innerHTML = `<option value="">ohne</option><optgroup label="Ollama · lokal">${(o.judge_models || []).map(m => `<option value="${esc(spec(m.model))}">${esc(m.model)}${S.bench.selected.has(m.model) ? " (bewertet sich selbst)" : ""}</option>`).join("")}</optgroup>`
    + (srcs.length ? `<optgroup label="Agent-CLI · extern">${srcs.map(s => `<option value="${esc(s.id)}"${s.available ? "" : " disabled"}>${esc(s.label)} · ${esc(JUDGE_ST[s.status] || s.status)}</option>`).join("")}</optgroup>` : "");
  sel.value = [...sel.options].some(x => x.value === jv && !x.disabled) ? jv : "";
  const cli = srcs.find(s => s.id === sel.value), n = (o.judge_models || []).length;
  $("#judge-model-field").classList.toggle("hidden", !cli);
  $("#judge-info").innerHTML = !sel.value ? "" : cli
    ? `<span class="c-amber">extern</span> · Aufgabe und Antwort (je höchstens ${(o.answer_limit || 2000).toLocaleString("de-DE")} Zeichen) gehen an ${esc(cli.service)}; der Verbrauch steht im Ergebnis.`
    : `<span class="c-green">lokal</span> · bewertet über den Ollama-Host`;
  const row = (cls, name, detail, tag, title) => `<div class="r" title="${esc(title || "")}"><span class="t"><span class="dot ${cls}"></span>${esc(name)} <span class="hint">${esc(detail)}</span></span><span class="pill c-${tag === "extern" ? "amber" : "dim"}">${tag}</span></div>`;
  $("#judge-sources").innerHTML = row(n ? "ok" : "err", "Ollama", n ? `${n} ${n === 1 ? "Modell" : "Modelle"}` : "keine Modelle", "lokal")
    + srcs.map(s => row(s.available ? "ok" : "warn", s.label, [JUDGE_ST[s.status] || s.status, s.version, s.login, s.detail].filter(Boolean).join(" · "), "extern", s.path || "")).join("");
}
function judgeSpec() {
  const v = $("#bench-judge").value; if (!v) return null;
  const m = $("#bench-judge-model").value.trim();
  return isCliJudge(v) && m ? `${v}:${m}` : v;
}
function judgeFromSpec(spec) {
  spec = spec || "";
  const head = spec.split(":")[0].toLowerCase();
  if (spec.startsWith("ollama:") || !isCliJudge(head) || ((S.bench.options || {}).judge_models || []).some(m => m.model === spec)) return [spec, ""];
  return [head, spec.slice(head.length + 1)];
}
function updateBenchSummary() {
  const o = S.bench.options; if (!o) return;
  const ms = o.models || [];
  $("#model-hint").textContent = ms.length ? `${S.bench.selected.size} von ${ms.length} gewählt` + (isNum(o.vram_mb) ? ` · VRAM ${(o.vram_mb / 1024).toFixed(1)} GiB` : "") : "";
  const n = benchTasks(), rep = Math.max(1, Math.min(10, +$("#bench-repeat").value || 1)), k = S.bench.selected.size;
  const est = o.baseline_s + k * (n * rep * o.seconds_per_task + o.seconds_per_model);
  $("#bench-estimate").textContent = k && n ? `${n * rep} Aufgaben × ${k} ${k === 1 ? "Modell" : "Modelle"} · ca. ${dur(est)}` : `${n} Aufgaben · kein Modell gewählt`;
  const running = S.bench.state && S.bench.state.running;
  $("#bench-start").disabled = !k || !n || running;
  $("#bench-start").textContent = running ? "Benchmark läuft" : "Benchmark starten";
}
$$("#bench-profile button").forEach(b => b.onclick = () => { S.bench.profile = b.dataset.v; renderBenchForm(); });
$("#bench-repeat").oninput = updateBenchSummary;
$("#bench-judge").onchange = e => { S.bench.judge = e.target.value; renderJudge(); };
$("#sel-all").onclick = () => { (S.bench.options?.models || []).filter(m => !m.embedding_only && (!S.bench.backend || S.bench.backend === "all" || m.backend === S.bench.backend)).forEach(m => S.bench.selected.add(m.key)); renderBenchForm(); };
$("#sel-none").onclick = () => { S.bench.selected.clear(); renderBenchForm(); };
$("#bench-rescan").onclick = () => loadBenchOptions();
$("#bench-backend").onchange = e => { S.bench.backend = e.target.value; renderModelTable(); };
async function loadBenchOptions() {
  $("#bench-models").innerHTML = `<div class="empty">Lade Modelle und Modelldetails …</div>`;
  try { S.bench.options = await api("/api/bench/options"); } catch (e) { $("#bench-models").innerHTML = `<div class="empty c-red">${esc(e.message)}</div>`; return; }
  const keys = new Set(S.bench.options.models.map(m => m.key));
  S.bench.selected = new Set([...S.bench.selected].filter(k => keys.has(k)));
  renderBenchForm();
}
$("#bench-start").onclick = async () => {
  $("#bench-error").textContent = "";
  const body = {models: [...S.bench.selected], profile: S.bench.profile, categories: catList(),
    repeat: +$("#bench-repeat").value || 1, cooldown: +$("#bench-cooldown").value || 0,
    judge: judgeSpec(), execute: $("#bench-exec").checked, settings: paramPayload()};
  try { await api("/api/bench/start", {body}); S.bench.current = null; setView("run"); pollBench(); }
  catch (e) { $("#bench-error").textContent = e.message; }
};
$("#bench-cancel").onclick = async () => { $("#bench-cancel").disabled = true; try { await api("/api/bench/cancel", {body: {}}); } catch (e) {} };

async function loadSessions() {
  try { S.bench.sessions = (await api("/api/bench/sessions")).sessions || []; } catch (e) { return; }
  const ss = S.bench.sessions;
  $("#session-count").textContent = ss.length ? String(ss.length) : "";
  const dayKey = iso => { const d = new Date(iso); return isNaN(d) ? "?" : d.toDateString(); };
  const dayLabel = iso => {
    const d = new Date(iso); if (isNaN(d)) return "Unbekannt";
    const t = new Date(); const y = new Date(t); y.setDate(t.getDate() - 1);
    return d.toDateString() === t.toDateString() ? "Heute" : d.toDateString() === y.toDateString() ? "Gestern"
      : d.toLocaleDateString("de-DE", {weekday: "short", day: "2-digit", month: "2-digit", year: "numeric"});
  };
  let lastDay = null;
  const card = s => {
    const res = s.results || [], top = res.slice(0, 3);
    const rows = top.map((m, i) => `<span class="mn${i === 0 && isNum(m.quality) ? " best" : ""}" title="${esc(m.model)}${m.params ? " · " + esc(m.params) : ""}${m.quant ? " " + esc(m.quant) : ""}${m.backend === "strata" ? " · Strata" : ""}">${esc(m.model)}${m.backend === "strata" ? " · Strata" : ""}</span>
        <span class="qb"><span class="bg-${qualCls(m.quality)}" style="width:${isNum(m.quality) ? m.quality : 0}%"></span></span>
        <span class="q c-${m.partial ? "dim" : qualCls(m.quality)}"${m.partial ? ` title="Teilergebnis: ${m.tasks || 0}${m.planned ? " von " + m.planned : ""} Aufgaben"` : ""}>${fx(m.quality, 1)}${m.partial && isNum(m.quality) ? "*" : ""}</span>
        <span class="t" title="Median Decode-Rate">${isNum(m.tps) ? m.tps.toFixed(0) + " t/s" : "–"}</span>`).join("");
    const params = Object.entries(s.changed_settings || {}).map(([k, v]) => `${k} ${v === true ? "an" : v === false ? "aus" : v ?? "Modell"}`).join(", ");
    const meta = [`${s.task_count} Aufg.${s.repeat > 1 ? " × " + s.repeat : ""}`, `${s.model_count} ${s.model_count === 1 ? "Modell" : "Modelle"}`,
      isNum(s.duration_s) ? dur(s.duration_s) : null, s.judge ? "Judge " + (s.judge_label || s.judge) + (s.judge_external ? " (extern)" : "") + (isNum(s.judge_total) && s.judge_rated < s.judge_total ? ` ${s.judge_rated}/${s.judge_total}` : "") : null, s.warnings ? `${s.warnings} Hinweis${s.warnings > 1 ? "e" : ""}` : null]
      .filter(Boolean).map(x => `<span>${esc(x)}</span>`).join("");
    return `<div tabindex="0" role="button" class="srow scard${s.bench_id === S.bench.current && S.bench.view === "result" ? " sel" : ""}" data-id="${esc(s.bench_id)}">
      <div class="l1"><span class="tm">${esc(new Date(s.started_at).toLocaleTimeString("de-DE", {hour: "2-digit", minute: "2-digit"}))}</span>
        <span class="c-dim">${esc(s.profile || "?")}</span><span class="hint" title="Suite-ID">${esc(String(s.suite_id || "").slice(0, 6))}</span>
        <span class="st c-${BSTATUS_CLS[s.status] || "dim"}">${esc(BSTATUS[s.status] || s.status)}</span></div>
      ${rows ? `<div class="mres">${rows}</div>` : `<div class="more">keine Modellergebnisse</div>`}
      ${res.length > 3 ? `<div class="more">+ ${res.length - 3} weitere${res.length - 3 === 1 ? "s Modell" : " Modelle"}</div>` : ""}
      <div class="l3">${meta}${params ? `<span class="pp" title="angepasste Modellparameter">${esc(params)}</span>` : ""}</div></div>`;
  };
  $("#sessions").innerHTML = ss.length ? ss.map(s => {
    const k = dayKey(s.started_at), head = k !== lastDay ? `<div class="sday">${esc(dayLabel(s.started_at))}</div>` : "";
    lastDay = k; return head + card(s);
  }).join("") : `<div class="empty">Noch keine Sitzungen gespeichert.</div>`;
  $$("#sessions .srow").forEach(r => r.onclick = () => showSession(r.dataset.id));
  if (!S.bench.view) {
    if (S.bench.state && S.bench.state.running) setView("run");
    else if (ss.length) showSession(ss[0].bench_id);
    else { setView("new"); if (!S.bench.options) loadBenchOptions(); }
  }
}
async function showSession(id) {
  S.bench.current = id;
  setView("result");
  try { S.bench.detail = await api("/api/bench/sessions/" + encodeURIComponent(id)); } catch (e) { $("#bench-result").innerHTML = `<div class="panel"><div class="empty c-red">${esc(e.message)}</div></div>`; return; }
  S.bench.model = null; renderResult();
}
async function applySession(s, catalog) {
  if (!S.bench.options) await loadBenchOptions();
  const o = S.bench.options; if (!o) return;
  S.bench.selected = new Set((s.models || []).map(r => (o.models.find(m => m.model === r.model && m.backend === (r.backend || "ollama")) || {}).key).filter(Boolean));
  const suite = s.suite || {}, op = s.options || {};
  S.bench.profile = suite.profile || "quick";
  const cs = [...new Set((suite.tasks || []).map(id => ((catalog || {})[id] || {}).category).filter(Boolean))];
  S.bench.cats = cs.length ? cs : null;
  $("#bench-repeat").value = op.repeat || 1;
  $("#bench-exec").checked = op.execute !== false;
  const [jv, jm] = judgeFromSpec((s.judge || {}).model);
  S.bench.judge = jv;
  const d = paramDefaults(), modern = "keep_alive" in op;
  S.bench.params = {};
  PARAMS.forEach(([k]) => {
    if (k === "keep_alive") S.bench.params[k] = op.keep_alive || d.keep_alive;
    else if (k === "num_predict") S.bench.params[k] = op.num_predict ?? "";
    else if (k === "think") S.bench.params[k] = op.think === true ? "an" : op.think === false ? "aus" : "";
    else S.bench.params[k] = modern ? (op[k] ?? "") : (op[k] ?? d[k]);
  });
  renderParams(); renderBenchForm();
  $("#bench-judge-model").value = jm;
  if (changedParams().length) $("#adv").open = true;
  setView("new");
}
function settingsText(op) {
  const parts = [["temp", op.temperature], ["top_p", op.top_p], ["top_k", op.top_k], ["min_p", op.min_p], ["rep", op.repeat_penalty],
    ["seed", op.seed], ["ctx", op.num_ctx], ["predict", op.num_predict], ["keep", op.keep_alive],
    ["think", op.think === true ? "an" : op.think === false ? "aus" : null]];
  return parts.filter(([, v]) => v !== undefined && v !== null && v !== "").map(([k, v]) => `${k} ${v}`).join(" · ");
}
const BCOLS = [["model", "Modell"], ["quality", "Qualität", 1], ["sd", "±", 1], ["judge", "Judge", 1], ["tps", "Tok/s", 1], ["ttft", "TTFT", 1], ["voll", "Voll %", 1], ["prefill", "Prefill/s", 1],
  ["load", "Laden", 1], ["j1k", "J/1k", 1], ["power", "Watt", 1], ["temp", "°C", 1], ["vram", "VRAM", 1], ["gpu", "GPU %", 1], ["qwh", "Q/Wh", 1]];
const pick = (a, b) => isNum(a) ? a : isNum(b) ? b : null;
function sensorTip(s, kind) {
  const f = (v, u) => isNum(v) ? v.toFixed(0) + u : "n/a";
  return kind === "power" ? `GPU ${f(s.gpu_power_med_w, " W")} · CPU ${f(s.cpu_power_med_w, " W")} (Median der Aufgaben-Mittel)`
    : `GPU ${f(s.gpu_temp_max_c, " °C")} · CPU ${f(s.cpu_temp_max_c, " °C")} (Höchstwert)`;
}
function sensorLine(s) {
  const part = (l, w, t) => (isNum(w) || isNum(t)) ? ` · ${l} ${[isNum(w) ? w.toFixed(0) + " W" : "", isNum(t) ? t.toFixed(0) + " °C max" : ""].filter(Boolean).join(" ")}` : "";
  return part("GPU", s.gpu_power_med_w, s.gpu_temp_max_c) + part("CPU", s.cpu_power_med_w, s.cpu_temp_max_c);
}
function sumOf(m) {  // ältere Sitzungen: Leistung/Temperatur aus den Aufgabenmetriken ableiten
  const s = m.summary || {};
  if ("gpu_power_med_w" in s) return s;
  const mt = (m.tasks || []).map(t => t.metrics).filter(Boolean), vals = k => mt.map(x => x[k]).filter(isNum);
  const med = a => { a = a.slice().sort((x, y) => x - y); return a.length ? (a[Math.floor((a.length - 1) / 2)] + a[Math.floor(a.length / 2)]) / 2 : null; };
  const max = a => a.length ? Math.max(...a) : null;
  return Object.assign({}, s, {gpu_power_med_w: med(vals("gpu_power_mean_w")), cpu_power_med_w: med(vals("cpu_power_mean_w")),
    gpu_temp_max_c: max(vals("temp_max_c")), cpu_temp_max_c: max(vals("cpu_temp_max_c"))});
}
function fullPct(s) { return isNum(s.tasks_scored) && s.tasks_scored > 0 && isNum(s.tasks_perfect) ? 100 * s.tasks_perfect / s.tasks_scored : null; }
function bval(m, k) {
  const s = sumOf(m);
  return {model: m.model, quality: s.quality, sd: s.quality_sd, voll: fullPct(s), judge: s.judge, tps: s.decode_tps_med, ttft: s.ttft_med_s, prefill: s.prefill_tps_med,
    load: (m.cold || {}).load_s, j1k: s.j_per_1k_out_med, power: pick(s.gpu_power_med_w, s.cpu_power_med_w), temp: pick(s.gpu_temp_max_c, s.cpu_temp_max_c), vram: m.vram_peak_mb, gpu: m.offload_gpu_pct, qwh: s.quality_per_wh}[k];
}
function renderResult() {
  const D = S.bench.detail; if (!D) return;
  const s = D.session, models = (s.models || []).filter(m => m && typeof m === "object");
  const hw = s.hardware || {}, suite = s.suite || {}, opt = s.options || {};
  const hasJudge = models.some(m => isNum((m.summary || {}).judge) || (m.tasks || []).some(t => t.judge_error));
  const hasSd = models.some(m => isNum((m.summary || {}).quality_sd));
  const cols = BCOLS.filter(c => (c[0] !== "judge" || hasJudge) && (c[0] !== "sd" || hasSd));
  const {col, desc} = S.bench.sort;
  const has = models.filter(m => bval(m, col) != null), miss = models.filter(m => bval(m, col) == null);
  has.sort((a, b) => { const x = bval(a, col), y = bval(b, col); const c = isNum(x) && isNum(y) ? x - y : String(x).localeCompare(String(y), "de"); return desc ? -c : c; });
  const sorted = has.concat(miss);
  const deltas = D.deltas || {};
  const cells = m => {
    const s = sumOf(m), d = deltas[m.model] || {};
    const dq = isNum(d.quality) ? ` <span class="${d.quality >= 0 ? "c-green" : "c-red"}" title="gegenüber vorheriger Sitzung">${d.quality >= 0 ? "+" : ""}${d.quality.toFixed(1)}</span>` : "";
    const dt = isNum(d.decode_tps) ? ` <span class="${d.decode_tps >= 0 ? "c-green" : "c-red"}">${d.decode_tps >= 0 ? "+" : ""}${d.decode_tps.toFixed(1)}</span>` : "";
    const out = {model: `<span class="mono">${esc(m.model)}</span>${m.backend === "strata" ? ' <span class="pill c-cyan" title="Strata-Server">Strata</span>' : ""}${m.status && m.status !== "completed" ? ` <span class="pill c-${BSTATUS_CLS[m.status] || "dim"}">${esc(BSTATUS[m.status] || m.status)}</span>` : ""}<div class="hint mono">${esc([m.params, m.quant].filter(Boolean).join(" · "))}</div>`,
      quality: `<span class="c-${qualCls(s.quality)}">${fx(s.quality, 1)}</span><span class="mini"><span class="bg-${qualCls(s.quality)}" style="width:${s.quality || 0}%"></span></span>${dq}`,
      sd: fx(s.quality_sd, 1), voll: fx(fullPct(s), 0), judge: fx(s.judge, 1), tps: `<span class="c-${rateCls(s.decode_tps_med)}">${fx(s.decode_tps_med, 1)}</span>${dt}`, ttft: secs(s.ttft_med_s),
      prefill: isNum(s.prefill_tps_med) ? tok(s.prefill_tps_med) : "–", load: secs((m.cold || {}).load_s), j1k: fx(s.j_per_1k_out_med, 0),
      power: `<span title="${esc(sensorTip(s, "power"))}">${fx(pick(s.gpu_power_med_w, s.cpu_power_med_w), 0)}</span>`,
      temp: `<span class="c-${tempCls(pick(s.gpu_temp_max_c, s.cpu_temp_max_c))}" title="${esc(sensorTip(s, "temp"))}">${fx(pick(s.gpu_temp_max_c, s.cpu_temp_max_c), 0)}</span>`,
      vram: isNum(m.vram_peak_mb) ? (m.vram_peak_mb / 1024).toFixed(1) + " G" : "–", gpu: `<span class="c-${offCls(m.offload_gpu_pct)}">${fx(m.offload_gpu_pct, 0)}</span>`, qwh: fx(s.quality_per_wh, 0)};
    return cols.map(([k, , n]) => `<td class="${n ? "n " : ""}col-${k}">${out[k]}</td>`).join("");
  };
  const head = cols.map(([k, l, n]) => `<th tabindex="0" class="sort${n ? " n" : ""}${k === col ? " active" : ""} col-${k}" data-k="${k}"${tip(HELP_BENCH, k)}${ariaSort(k === col, desc)}>${l}${k === col ? (desc ? " ▾" : " ▴") : ""}</th>`).join("");
  const cats = Object.keys(D.catalog ? Object.fromEntries(Object.values(D.catalog).map(t => [t.category, 1])) : {});
  const usedCats = cats.filter(c => models.some(m => isNum(((m.scores || {}).categories || (m.summary || {}).categories || {})[c])));
  const catNames = (S.bench.options || {}).categories || {};
  const heat = usedCats.length ? `<div class="panel"><div class="ph"><h2>Kategorien</h2><span class="sub">Score 0–100 je Kategorie</span></div><div class="tbl-wrap"><table class="heat">
     <thead><tr><th>Modell</th>${usedCats.map(c => `<th class="n" style="text-align:center">${esc(catNames[c] || c)}</th>`).join("")}</tr></thead><tbody>
     ${sorted.map(m => { const cs = (m.summary || {}).categories || (m.scores || {}).categories || {};
        return `<tr><td class="mono">${esc(m.model)}</td>${usedCats.map(c => { const v = cs[c]; return `<td class="h">${isNum(v) ? `<span class="c-${scoreCls(v)}" style="background:color-mix(in srgb, var(--${scoreCls(v)}) ${Math.round(8 + v * 14)}%, transparent)">${Math.round(v * 100)}</span>` : `<span class="c-dim">–</span>`}</td>`; }).join("")}</tr>`; }).join("")}
     </tbody></table></div></div>` : "";
  const warn = (s.warnings || []).map(w => `<div class="note">${esc(w)}</div>`).join("")
    + (D.ceiling ? `<div class="note ceiling">${esc(D.ceiling)}</div>` : "");
  const prev = D.previous ? `Vergleich mit ${esc(whenLong(D.previous.started_at))}` : "keine frühere Sitzung mit gleicher Suite";
  const meta = [["Gestartet", when(s.started_at)], ["Dauer", dur((S.bench.sessions.find(x => x.bench_id === s.bench_id) || {}).duration_s)], ["Status", BSTATUS[s.status] || s.status], ["Profil", `${suite.profile || "?"} · ${(suite.tasks || []).length} × ${opt.repeat || 1}`],
    ["Suite", String(suite.id || "").slice(0, 12)], ["Ollama", hw.ollama_version || "–"], ["Judge", s.judge ? (s.judge.external ? `${s.judge.label || s.judge.model} · extern` : `${s.judge.model}${isNum(s.judge.total) ? ` · ${s.judge.rated}/${s.judge.total} bewertet` : ""}`) : "–"]];
  const jd = s.judge, ju = jd && jd.usage;
  if (jd && jd.external) {  // Quelle des externen Judges: Bewertungen, CLI-Version, Verbrauch
    if (isNum(jd.total)) meta.push(["Bewertet", `${jd.rated}/${jd.total}`]);
    if (jd.version) meta.push(["Judge-CLI", jd.version]);
    if (ju && isNum(ju.input)) meta.push(["Judge-Tokens", `${tok(ju.input)} ein · ${tok(ju.output)} aus · ${ju.calls || 0} ${ju.calls === 1 ? "Aufruf" : "Aufrufe"}`]);
  }
  const custom = (S.bench.sessions.find(x => x.bench_id === s.bench_id) || {}).custom_settings;
  $("#bench-result").innerHTML = `<div class="grid g-result${heat ? " with-heat" : ""}">
   <div class="panel"><div class="ph"><h2>Ergebnis</h2><span class="sub">${esc(String(s.bench_id).slice(0, 8))}</span>
     <span class="right"><span class="hint">${prev}</span><span class="exports" role="group" aria-label="Export"><a class="iconbtn" href="/api/bench/export/${encodeURIComponent(s.bench_id)}?format=csv" download title="Eine Zeile je Modell (CSV)">CSV</a> <a class="iconbtn" href="/api/bench/export/${encodeURIComponent(s.bench_id)}?format=csv&detail=1" download title="Eine Zeile je Aufgabe mit Prompt und allen Metriken (CSV, ohne Antworten)">CSV Aufgaben</a> <a class="iconbtn" href="/api/bench/export/${encodeURIComponent(s.bench_id)}?format=csv&answers=1" download title="Eine Zeile je Aufgabe mit Prompt, allen Metriken und der gespeicherten (gekürzten) Antwort (CSV)">CSV Antworten</a> <a class="iconbtn" href="/api/bench/export/${encodeURIComponent(s.bench_id)}?format=json" download title="Vollständige Sitzung inkl. Prompts, Metriken und gekürzter Antworten (JSON)">JSON</a></span> <button class="iconbtn" id="apply-session" title="Modelle, Aufgaben und Parameter in einen neuen Lauf übernehmen">Einstellungen übernehmen</button></span></div>
    <div class="kpis">${meta.map(([k, v]) => `<div class="kpi"><div class="k">${k}</div><div class="v" style="font-size:13px">${esc(v)}</div></div>`).join("")}</div>
    <div class="pb hint mono" style="border-bottom:1px solid var(--line)">Modellparameter: ${esc(settingsText(opt)) || "–"}${custom ? ` <span class="cap" style="color:var(--cyan)">angepasst</span>` : ""}</div>
    ${warn ? `<div class="pb">${warn}</div>` : ""}
    <div class="tbl-wrap"><table id="lead"><thead><tr>${head}</tr></thead><tbody>${sorted.map((m, i) => `<tr tabindex="0" class="click${m.model === S.bench.model ? " sel" : ""}" data-m="${esc(m.model)}">${cells(m)}</tr>`).join("") || `<tr><td class="empty" colspan="${cols.length}">Keine Modellergebnisse.</td></tr>`}</tbody></table></div>
    <div class="pb hint">${esc(hw.cpu || "")}${hw.gpus && hw.gpus.length ? " · " + esc(hw.gpus.join(", ")) : ""}${isNum(hw.ram_gb) ? " · " + hw.ram_gb + " GB RAM" : ""} · Median je Aufgabe; Qualität = Mittel der Kategorien.</div>
   </div>${heat}<div id="task-panel"></div></div>`;
  $("#apply-session").onclick = () => applySession(s, D.catalog);
  $$("#lead th.sort").forEach(th => th.onclick = () => { const k = th.dataset.k; S.bench.sort = {col: k, desc: S.bench.sort.col === k ? !S.bench.sort.desc : k !== "model" && k !== "ttft" && k !== "load" && k !== "j1k"}; renderResult(); });
  $$("#lead tr.click").forEach(tr => tr.onclick = () => { S.bench.model = tr.dataset.m === S.bench.model ? null : tr.dataset.m; renderResult(); });
  renderTasks();
}
function renderTasks() {
  const D = S.bench.detail, name = S.bench.model, el = $("#task-panel");
  if (!el) return;
  const m = name && (D.session.models || []).find(x => x.model === name);
  if (!m) { el.innerHTML = `<div class="hint" style="padding:2px 2px">Modellzeile anklicken für Aufgabendetails.</div>`; return; }
  const cold = m.cold || {}, sm = m.summary || {};
  const rows = (m.tasks || []).map((t, i) => { const x = t.metrics || {};
    return `<tr tabindex="0" class="click" data-i="${i}"><td><span class="sym c-${scoreCls(t.score)}">${sym(t.score)}</span></td><td class="mono">${esc(t.task_id)}${t.rep > 1 ? ` <span class="c-dim">#${t.rep}</span>` : ""}</td>
     <td class="n c-${scoreCls(t.score)}">${isNum(t.score) ? (t.score * 100).toFixed(0) : "–"}</td><td class="n">${t.judge && isNum(t.judge.score) ? (t.judge.score * 100).toFixed(0) : t.judge_error ? `<span class="c-amber" title="${esc(t.judge_error)}">Fehler</span>` : "–"}</td>
     <td class="n">${tok(x.output_tokens)}</td><td class="n c-${rateCls(x.decode_tps)}">${fx(x.decode_tps, 1)}</td><td class="n">${secs(x.first_token_duration_s)}</td><td class="n">${secs(x.wall_s)}</td>
     <td class="trunc" style="max-width:340px" title="${esc(t.check)}">${esc(t.check)}${t.truncated ? ' <span class="pill c-amber">Tokenlimit</span>' : ""}</td></tr>`; }).join("");
  el.innerHTML = `<div class="panel"><div class="ph"><h2>Aufgaben</h2><span class="sub">${esc(m.model)}</span>
     <span class="right hint mono">Kaltstart ${secs(cold.load_s)} · TTFT ${secs(cold.ttft_s)} · ${fx(sm.wall_s, 0, " s")} gesamt${isNum(sm.energy_wh) ? " · " + sm.energy_wh.toFixed(3) + " Wh" : ""}${sensorLine(sumOf(m))}</span></div>
     <div class="tbl-wrap"><table><thead><tr><th></th><th>Aufgabe</th><th class="n">Score</th><th class="n">Judge</th><th class="n">Tokens</th><th class="n">Tok/s</th><th class="n">TTFT</th><th class="n">Zeit</th><th>Prüfung</th></tr></thead>
     <tbody>${rows || `<tr><td colspan="9" class="empty">Keine Aufgaben.</td></tr>`}</tbody></table></div></div>`;
  $$("#task-panel tr.click").forEach(tr => tr.onclick = () => showTask(m, m.tasks[+tr.dataset.i]));
}
function showTask(m, t) {
  const x = t.metrics || {};
  const kv = [["Modell", m.model], ["Aufgabe", t.task_id], ["Kategorie", ((S.bench.options || {}).categories || {})[t.category] || t.category], ["Wiederholung", t.rep],
    ["Score", isNum(t.score) ? (t.score * 100).toFixed(0) + " / 100" : "n/a"], ["Prüfung", t.check], ["Fehler", t.error],
    ["Judge", t.judge ? `${fx(t.judge.score * 100, 0)} – ${t.judge.reason || ""}` : t.judge_error ? "Fehler: " + t.judge_error : null], ["Prompt-Tokens", tok(x.prompt_tokens)], ["Ausgabe-Tokens", tok(x.output_tokens)],
    ["Tok/s", fx(x.decode_tps, 1)], ["Prefill/s", fx(x.prefill_tps, 0)], ["TTFT", secs(x.first_token_duration_s)], ["Wandzeit", secs(x.wall_s)],
    ["Energie", isNum(x.energy_j) ? x.energy_j.toFixed(0) + " J" : null], ["CPU Ø", fx(x.cpu_mean_pct, 0, " %")], ["GPU Ø", fx(x.gpu_util_mean_pct, 0, " %")],
    ["VRAM-Spitze", isNum(x.vram_peak_mb) ? x.vram_peak_mb + " MiB" : null], ["GPU Power Ø", fx(x.gpu_power_mean_w, 0, " W")], ["CPU Power Ø", fx(x.cpu_power_mean_w, 0, " W")],
    ["GPU Temp max", fx(x.temp_max_c, 1, " °C")], ["CPU Temp max", fx(x.cpu_temp_max_c, 1, " °C")]]
    .filter(([, v]) => v !== null && v !== undefined && v !== "" && v !== "–");
  openDrawer("Aufgabe " + t.task_id, `<dl class="kv">${kv.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
    <h3 class="c-cyan" style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;margin:16px 0 6px">Antwort</h3>
    <div class="answer">${t.answer ? esc(t.answer) : '<span class="c-dim">keine Antwort gespeichert</span>'}</div>`);
}

const PHASE = {start: "Start", baseline: "Leerlauf-Messung", model: "Kaltstart", task: "Aufgaben", judge: "Judge-Bewertung", restore: "Vorheriger Zustand wird wiederhergestellt", cancelling: "Abbruch angefordert …", done: "beendet"};
function renderRun(b, st) {
  const side = $("#side-run");
  side.classList.toggle("hidden", !b.running);
  if (!b.running) return;
  $("#bench-cancel").disabled = b.phase === "cancelling";
  if (S.bench.phaseName !== b.phase + (b.progress || {}).model) { S.bench.phaseName = b.phase + (b.progress || {}).model; S.bench.phaseAt = Date.now(); }
  const slow = b.phase === "model" && Date.now() - S.bench.phaseAt > 20000;
  $("#run-phase").textContent = (PHASE[b.phase] || b.phase) + (slow ? " · erste Antwort dauert länger als üblich (nach einem Neustart von Ollama einmalig normal)" : "");
  const cfg = b.config || {}, p = b.progress || {}, nm = (cfg.models || []).length;
  const done = b.tasks_done || 0, totalAll = b.tasks_total || null;
  const frac = totalAll ? Math.min(1, done / totalAll) : 0;
  side.morphHTML = `<div class="l1"><span><span class="dot live"></span>läuft</span><span class="st c-cyan">${totalAll ? `${done}/${totalAll}` : PHASE[b.phase] || ""}</span></div>
    <div class="l2">${esc(p.model || "Vorbereitung …")}</div>`;
  side.onclick = () => setView("run");
  $("#run-bar").style.width = (frac * 100).toFixed(1) + "%";
  const remain = isNum(b.estimate_s) && isNum(b.elapsed_s) ? Math.max(0, b.estimate_s - b.elapsed_s) : null;
  const mi = Math.min(nm, (b.models_done || 0) + (b.phase === "judge" ? 0 : 1));
  const stats = b.model_stats || {}, cur = stats[p.model] || {};
  const avgScore = st2 => st2.scored ? (100 * st2.score_sum / st2.scored).toFixed(0) : "–";
  const avgTps = st2 => st2.tps_n ? (st2.tps_sum / st2.tps_n).toFixed(1) : "–";
  const profileLabel = {quick: "quick", full: "full", hard: "hard"}[cfg.profile] || cfg.profile || "–";
  $("#run-head").morphHTML = [["Modell", `${esc(p.model || "–")} <span class="c-dim">${mi}/${nm}</span>`], ["Aufgabe", `${esc(p.task_id || "–")}${p.number ? ` <span class="c-dim">${p.number}/${p.total}</span>` : ""}`],
    ["Kategorie", esc(p.category || "–")], ["Wiederholung", p.rep != null && cfg.repeat > 1 ? `${p.rep}/${cfg.repeat}` : (cfg.repeat > 1 ? "–" : "1/1")],
    ["Ø Score (Modell)", avgScore(cur)], ["Ø t/s (Modell)", avgTps(cur)],
    ["Verstrichen", dur(b.elapsed_s)], ["Rest ca.", remain !== null ? dur(remain) : "–"], ["Fortschritt", totalAll ? `${done}/${totalAll}` : "–"],
    ["Profil", esc(profileLabel)], ["Pause", cfg.cooldown ? dur(cfg.cooldown) : "keine"],
    ["Judge", cfg.judge ? esc(cfg.judge_label || cfg.judge) + (cfg.judge_external ? ' <span class="pill c-amber">extern</span>' : "") + (b.judge ? ` <span class="c-dim">${b.judge.rated} bewertet${b.judge.failed ? `, ${b.judge.failed} Fehler` : ""}</span>` : "") : "–"],
    ["Code ausführen", cfg.execute === false ? "aus" : "an"],
    ["Parameter", `<span class="hint">${esc(settingsText(cfg.settings || {}))}</span>`]]
    .map(([k, v]) => `<div><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");
  const perModel = b.per_model || 0, models = cfg.models || [];
  const qState = (m, i) => i < (b.models_done || 0) ? ["fertig", "green", "✓"] : m === p.model && b.phase !== "judge" && i === (b.models_done || 0) ? ["läuft", "cyan", "▶"] : b.phase === "judge" ? ["fertig", "green", "✓"] : ["wartet", "dim", "·"];
  const joule = j => !isNum(j) ? "–" : j < 360 ? j.toFixed(0) + " J" : (j / 3600).toFixed(2) + " Wh";
  const sum = (x, k) => x[k + "_n"] ? x[k + "_sum"] : null, avgTtft = x => x.ttft_s_n ? x.ttft_s_sum / x.ttft_s_n : null;
  const total = {};
  Object.values(stats).forEach(x => ["wall_s", "energy_j", "ttft_s"].forEach(k => { total[k + "_sum"] = (total[k + "_sum"] || 0) + (x[k + "_sum"] || 0); total[k + "_n"] = (total[k + "_n"] || 0) + (x[k + "_n"] || 0); }));
  const waiting = q => q[0] === "wartet";
  $("#run-queue").morphHTML = `<table><thead><tr><th style="width:30px"></th><th>Warteschlange</th><th>Status</th><th class="n">Aufgaben</th><th class="n">Ø Score</th><th class="n">Ø t/s</th><th class="n" title="Ø Zeit bis zum ersten Token">Ø TTFT</th><th class="n" title="Summe der Aufgabenlaufzeiten">Dauer</th><th class="n" title="Gemessene Energie der Aufgaben (CPU+GPU, soweit messbar)">Strom</th><th class="n">Fehler</th></tr></thead><tbody>` +
    models.map((m, i) => { const q = qState(m, i), x = stats[m] || {}, d = i < (b.models_done || 0) && perModel ? Math.max(x.done || 0, perModel) : (x.done || 0);
      return `<tr class="${waiting(q) ? "off" : ""}"><td class="c-${q[1]}">${q[2]}</td><td class="mono">${esc(m)}</td><td class="c-${q[1]}">${q[0]}</td>
        <td class="n">${waiting(q) ? "–" : perModel ? `${d}/${perModel}` : d}</td><td class="n">${avgScore(x)}</td><td class="n">${avgTps(x)}</td><td class="n">${waiting(q) ? "–" : secs(avgTtft(x))}</td><td class="n">${waiting(q) ? "–" : dur(sum(x, "wall_s"))}</td><td class="n">${waiting(q) ? "–" : joule(sum(x, "energy_j"))}</td><td class="n ${x.errors ? "c-red" : ""}">${x.errors || 0}</td></tr>`; }).join("") +
    (cfg.judge ? `<tr class="${b.phase === "judge" ? "" : "off"}"><td class="c-${b.phase === "judge" ? "cyan" : "dim"}">${b.phase === "judge" ? "▶" : "·"}</td><td class="mono">${esc(cfg.judge_label || cfg.judge)} <span class="c-dim">(Judge${cfg.judge_external ? ", extern" : ""})</span></td><td class="c-${b.phase === "judge" ? "cyan" : "dim"}">${b.phase === "judge" ? "läuft" : "wartet"}</td><td class="n">${b.judge ? b.judge.rated : "–"}</td><td></td><td></td><td></td><td></td><td></td><td class="n">${b.judge && b.judge.failed ? b.judge.failed : ""}</td></tr>` : "") +
    (total.wall_s_n ? `<tr class="tot"><td></td><td><b>Gesamt</b></td><td></td><td class="n">${b.tasks_done || 0}${b.tasks_total ? "/" + b.tasks_total : ""}</td><td></td><td></td><td class="n">${secs(avgTtft(total))}</td><td class="n">${dur(sum(total, "wall_s"))}</td><td class="n">${joule(sum(total, "energy_j"))}</td><td class="n">${models.reduce((a, m) => a + ((stats[m] || {}).errors || 0), 0) || 0}</td></tr>` : "") + `</tbody></table>`;
  $("#run-log").morphHTML = b.log.slice().reverse().map(e => `<div><span class="c-${scoreCls(e.score)}">${sym(e.score)}</span><span class="mono" style="overflow:hidden;text-overflow:ellipsis">${esc(e.model)}</span>
    <span>${esc(e.task_id)}</span><span class="c-${scoreCls(e.score)}">${isNum(e.score) ? (e.score * 100).toFixed(0) : "–"}</span><span class="c-${rateCls(e.decode_tps)}">${fx(e.decode_tps, 1)} t/s</span><span title="${esc(e.check)}">${esc(e.check)}</span></div>`).join("")
    || `<div style="display:block" class="c-dim">Warte auf erste Aufgabe …</div>`;
  const s = st && st.sensors;
  if (s) {
    const pwr = (w, lim, dflt) => { const p = lim > 0 ? 100 * w / lim : 100 * w / dflt; return meter("Power", p, w.toFixed(0) + " W", utilCls(p), lim > 0 ? "Grenze " + lim.toFixed(0) + " W" : "keine Grenze"); };
    const tmp = t => meter("Temp", t, t.toFixed(0) + " °C", tempCls(t));
    const note = (label, text) => `<div class="meter"><span class="lbl">${label}</span><span></span><span class="val c-dim">${text}</span></div>`;
    const c = s.cpu, gpus = s.gpus || [];
    let h = meter("CPU", c.pct, fx(c.pct, 0, "%"), utilCls(c.pct)) +
      (isNum(c.power_w) ? pwr(c.power_w, c.power_limit_w, 65) : "") +
      (isNum(c.temp_c) ? tmp(c.temp_c) : "") +
      meter("RAM", s.ram.pct, fx(s.ram.pct, 0, "%"), utilCls(s.ram.pct));
    gpus.forEach((g, i) => {
      const tag = gpus.length > 1 ? `GPU${i}` : "GPU";
      h += meter(tag, g.util, isNum(g.util) ? g.util + "%" : "n/a", utilCls(g.util), g.name);
      if (isNum(g.mem_total)) h += meter("VRAM", g.vram_pct, fx(g.vram_pct, 0, "%"), vramCls(g), isUma(g) ? "fester iGPU-Speicher (UMA)" : "");
      if (g.power_scope === "cpu") h += note("Power", "in CPU");
      else if (isNum(g.power_watt)) h += pwr(g.power_watt, g.power_limit, 115);
      if (isNum(g.temp_c)) h += tmp(g.temp_c);
    });
    $("#run-sensors").morphHTML = h;
  }
}
async function pollBench() {
  let b; try { b = await api("/api/bench/state"); } catch (e) { return; }
  const was = S.bench.lastRunning;
  S.bench.state = b; S.bench.lastRunning = b.running;
  renderRun(b, S.status);
  if (b.running && !was && S.bench.view !== "run") setView("run");
  if (!b.running && S.bench.view === "run" && !was) { if (S.bench.sessions.length) showSession(S.bench.sessions[0].bench_id); else setView("new"); }
  if (was && !b.running) {
    announce("Benchmark beendet");
    if (b.error) $("#bench-error").textContent = b.error;
    await loadSessions(); if (b.bench_id) showSession(b.bench_id);
  }
  updateBenchSummary();
}

/* ---------------- Ollama-Verwaltung ---------------- */
// Modelle über die Ollama-API verwalten; Serverkonfiguration nur lesen und als Snippet ausgeben.
const SUGGEST = ["qwen3:8b", "qwen3:14b", "qwen3:30b-a3b", "gemma3:12b", "gemma3:27b", "llama3.2:3b", "llama3.1:8b", "mistral-small3.2:24b",
  "deepseek-r1:14b", "gpt-oss:20b", "phi4:14b", "nomic-embed-text", "bge-m3"];
$("#pull-suggest").innerHTML = SUGGEST.map(n => `<option value="${esc(n)}">`).join("");
const VARIANT_PARAMS = [["num_ctx", "Kontextfenster in Token", "256"], ["num_predict", "max. Ausgabetokens (-1 = unbegrenzt)", "1"],
  ["temperature", "Zufälligkeit 0–2", "0.05"], ["top_p", "Nucleus-Sampling 0–1", "0.05"], ["top_k", "Kandidaten je Schritt", "1"],
  ["min_p", "Mindestwahrscheinlichkeit 0–1", "0.01"], ["repeat_penalty", "Strafe für Wiederholungen", "0.05"], ["seed", "Startwert", "1"],
  ["num_gpu", "Schichten auf der GPU (-1 = auto)", "1"], ["num_thread", "CPU-Threads", "1"]];
function admError(msg) { S.adm.error = msg || ""; $("#adm-error").textContent = S.adm.error; $("#adm-error").style.padding = msg ? "8px 14px" : "0 14px"; }
async function admPost(action, body, okMsg) {
  try { const r = await api("/api/ollama/" + action, {body}); admError(""); if (okMsg) flash(okMsg); return r; }
  catch (e) { admError(e.message); return null; }
}
function flash(msg) { announce(msg); $("#adm-count").textContent = msg; S.adm.flashUntil = Date.now() + 4000; }
async function loadAdmin() {
  S.adm.lastLoad = Date.now();
  try { S.adm.models = await api("/api/ollama/models"); if (/nicht erreichbar/.test(S.adm.error)) admError(""); }
  catch (e) { S.adm.models = null; admError(e.message); }
  renderAdmin();
}
const ADM_COLS = [["name", "Modell"], ["family", "Familie", "opt"], ["params", "Param."], ["quant", "Quant.", "opt"], ["size", "Größe", "n"],
  ["context_length", "Kontext", "n opt"], ["modified_at", "Geändert", "opt"], ["loaded", "Status"]];
function renderAdmin() {
  const d = S.adm.models;
  if (!d) { $("#adm-models").morphHTML = `<div class="empty c-red">Modellliste nicht verfügbar.</div>`; $("#adm-kpis").innerHTML = ""; return; }
  const disk = d.disk;
  $("#adm-kpis").morphHTML = [["Modelle", d.models.length], ["Belegt", bytes(d.total_size)], ["Geladen", d.loaded],
    ["Frei", disk ? bytes(disk.free) + `<small>von ${bytes(disk.total)}</small>` : "–"]].map(([k, v]) => `<div class="kpi"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");
  $$("#adm-kpis .kpi")[3].title = disk ? "Dateisystem unter " + disk.path : "Speicherort unbekannt oder Ollama nicht lokal";
  const f = S.adm.filter.toLowerCase(), sort = S.adm.sort;
  const ms = d.models.filter(m => !f || m.name.toLowerCase().includes(f) || String(m.family || "").toLowerCase().includes(f));
  ms.sort((a, b) => { const x = a[sort.col] ?? "", y = b[sort.col] ?? ""; const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), "de", {numeric: true}); return sort.desc ? -c : c; });
  if (!S.adm.flashUntil || Date.now() > S.adm.flashUntil) $("#adm-count").textContent = ms.length === d.models.length ? "" : `${ms.length} von ${d.models.length}`;
  if (!ms.length) { $("#adm-models").morphHTML = `<div class="empty">${d.models.length ? "Kein Modell passt zum Filter." : "Keine Modelle installiert – oben einen Namen eingeben und herunterladen."}</div>`; return; }
  const lock = d.bench_running ? ` disabled title="während eines Benchmarks gesperrt"` : "";
  $("#pull-start").disabled = d.bench_running; $("#update-all").disabled = d.bench_running || !!S.adm.updating;
  $("#pull-start").title = d.bench_running ? "während eines Benchmarks gesperrt" : "";
  const head = ADM_COLS.map(([k, l, c]) => `<th tabindex="0" class="sort${c ? " " + c : ""}${sort.col === k ? " active" : ""}" data-k="${k}"${tip(HELP_ADM, k)}${ariaSort(sort.col === k, sort.desc)}>${l}${sort.col === k ? (sort.desc ? " ↓" : " ↑") : ""}</th>`).join("") + `<th></th>`;
  $("#adm-models").morphHTML = `<table><thead><tr>${head}</tr></thead><tbody>` + ms.map(m => {
    const gp = m.loaded && m.loaded_size ? 100 * (m.size_vram || 0) / m.loaded_size : null;
    const st = m.loaded ? `<span class="c-${offCls(gp)}" title="geladen · ${fx(gp, 0)} % im VRAM · ${esc(unloadText(m.expires_at))}">● ${fx(gp, 0)} % GPU</span>` : `<span class="c-dim">–</span>`;
    return `<tr tabindex="0" class="click" data-n="${esc(m.name)}"><td class="mono">${esc(m.name)}${(m.capabilities || []).filter(c => c !== "completion").map(c => ` <span class="cap">${esc(c)}</span>`).join("")}</td>
      <td class="opt">${esc(m.family || "–")}</td><td>${esc(m.params || "–")}</td><td class="opt">${esc(m.quant || "–")}</td><td class="n">${bytes(m.size)}</td>
      <td class="n opt">${isNum(m.context_length) ? tok(m.context_length) : "–"}</td><td class="opt">${when(m.modified_at)}</td><td>${st}</td>
      <td><div class="acts">${S.adm.busy[m.name] ? `<button class="iconbtn" disabled>${S.adm.busy[m.name]}</button>` : m.loaded ? `<button class="iconbtn" data-a="unload"${lock}>Entladen</button>` : `<button class="iconbtn" data-a="load"${lock || ` title="Lädt das Modell mit der Verweildauer des Servers; andere Dauer in den Details"`}>Laden</button>`}
        <button class="iconbtn del" data-a="delete"${lock}>Löschen</button></div></td></tr>`;
  }).join("") + `</tbody></table>`;
  $$("#adm-models th.sort").forEach(th => th.onclick = () => { const k = th.dataset.k; S.adm.sort = {col: k, desc: sort.col === k ? !sort.desc : ["size", "modified_at", "loaded", "context_length"].includes(k)}; renderAdmin(); });
  $$("#adm-models tr.click").forEach(tr => tr.onclick = e => {
    const name = tr.dataset.n, a = e.target.closest("button")?.dataset.a;
    if (a) { e.stopPropagation(); modelAction(a, name, e.target); } else showModel(name);
  });
}
async function modelAction(a, name, btn) {
  if (a === "delete" && !confirm(`Modell „${name}“ wirklich löschen?\n\nDie Dateien werden entfernt; gemeinsam genutzte Schichten bleiben für andere Modelle erhalten. Erneut verfügbar nur durch einen neuen Download.`)) return;
  if (S.adm.busy[name]) return;
  const label = {load: "lädt …", unload: "entlädt …", delete: "löscht …"}[a] || "…";
  // Die Dauer gilt nur für den Knopf im Detailfenster; in der Liste entscheidet der Server.
  const keep = a === "load" && btn && btn.id === "mdl-load" ? $("#mdl-keep").value : "";
  S.adm.busy[name] = label;  // übersteht das Neuzeichnen der Liste
  if (btn) { btn.disabled = true; btn.textContent = label; }
  renderAdmin();
  const r = await admPost(a, keep ? {model: name, keep_alive: keep} : {model: name},
    {load: `${name} geladen`, unload: `${name} entladen`, delete: `${name} gelöscht`}[a]);
  delete S.adm.busy[name];
  if (r && a === "delete") closeDrawer();
  await loadAdmin();
  if (r && a !== "delete" && $("#drawer").classList.contains("open") && S.adm.detail === name) showModel(name);
}
async function showModel(name) {
  S.adm.detail = name;
  openDrawer(name, `<div class="empty">Lade Details …</div>`);
  let m; try { m = await api("/api/ollama/show?model=" + encodeURIComponent(name)); } catch (e) { $("#drawer-body").innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
  if (S.adm.detail !== name) return;
  const row = (S.adm.models?.models || []).find(x => x.name === name) || {};
  const det = m.details || {}, lock = S.adm.models?.bench_running ? " disabled" : "";
  const kv = [["Familie", det.family], ["Parameter", det.parameter_size], ["Quantisierung", det.quantization_level], ["Format", det.format],
    ["Größe", bytes(row.size)], ["Digest", row.digest], ["Basis", det.parent_model], ["Geändert", whenLong(m.modified_at)], ["Fähigkeiten", (m.capabilities || []).join(", ")]]
    .concat(Object.entries(m.model_info || {}).map(([k, v]) => [k, typeof v === "number" && v >= 1e9 ? (v / 1e9).toFixed(1) + "B" : typeof v === "number" && v >= 1e6 ? tok(v) : v]))
    .filter(([, v]) => v !== undefined && v !== null && v !== "" && v !== "–");
  const pre = (t, s) => s ? `<h3 class="dh">${t}</h3><div class="answer">${esc(s)}</div>` : "";
  $("#drawer-body").innerHTML = `
    <div class="acts" style="justify-content:flex-start;gap:8px;margin-bottom:10px;flex-wrap:wrap">
      ${row.loaded ? `<button class="btn sm" id="mdl-unload"${lock}>Entladen</button>` : `<button class="btn sm" id="mdl-load"${lock}>Laden</button>
      <select id="mdl-keep" title="keep_alive beim Laden" aria-label="Verweildauer beim Laden"><option value="">Standard des Servers</option><option value="-1">dauerhaft</option><option value="5m">5 min</option><option value="30m">30 min</option><option value="1h">1 h</option><option value="4h">4 h</option></select>`}
      <button class="btn sm danger" id="mdl-delete" style="margin-left:auto"${lock}>Löschen</button></div>
    ${row.loaded ? `<div class="hint" style="margin-bottom:8px">Geladen · ${bytes(row.size_vram)} VRAM von ${bytes(row.loaded_size)} · ctx ${row.loaded_context ?? "–"} · ${esc(unloadText(row.expires_at))}</div>` : ""}
    <dl class="kv">${kv.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
    <h3 class="dh">Kopieren</h3>
    <div class="form"><div class="field"><span>Neuer Name</span><input type="text" id="cp-name" value="${esc(name.split(":")[0] + ":kopie")}" spellcheck="false"></div></div>
    <button class="btn sm" id="cp-go">Kopie anlegen</button>
    <h3 class="dh">Variante mit eigenen Parametern</h3>
    <div class="hint" style="margin-bottom:6px">Legt ein neues Modell auf derselben Basis an (keine zusätzlichen Gewichte). Leere Felder übernehmen den Wert des Modells.</div>
    <div class="form"><div class="field"><span>Name</span><input type="text" id="var-name" value="${esc(name.split(":")[0] + ":custom")}" spellcheck="false"></div></div>
    <div class="pgrid2 form">${VARIANT_PARAMS.map(([k, h, st]) => `<div class="field" title="${esc(h)}"><span>${k}</span><input type="number" step="${st}" data-p="${k}" placeholder="${esc(paramFromModelfile(m.parameters, k))}"></div>`).join("")}</div>
    <div class="form"><div class="field" style="align-items:start"><span>System-Prompt</span><textarea id="var-system" rows="3" maxlength="4000" placeholder="${esc((m.system || "").slice(0, 120) || "optional")}"></textarea></div></div>
    <button class="btn sm primary" id="var-go">Variante erstellen</button> <span class="err" id="var-err"></span>
    ${pre("Parameter", m.parameters)}${pre("System", m.system)}${pre("Template", m.template)}${pre("Modelfile", m.modelfile)}${pre("Lizenz", m.license)}`;
  labelFields($("#drawer-body"));
  const b = id => $("#" + id);
  if (b("mdl-load")) b("mdl-load").onclick = e => modelAction("load", name, e.target);
  if (b("mdl-unload")) b("mdl-unload").onclick = e => modelAction("unload", name, e.target);
  b("mdl-delete").onclick = e => modelAction("delete", name, e.target);
  b("cp-go").onclick = async () => { const dst = b("cp-name").value.trim(); if (await admPost("copy", {source: name, destination: dst}, `${name} → ${dst} kopiert`)) { await loadAdmin(); showModel(dst); } };
  b("var-go").onclick = async e => {
    const parameters = {}; $$("#drawer-body [data-p]").forEach(i => { if (i.value.trim() !== "") parameters[i.dataset.p] = i.value.trim(); });
    const dst = b("var-name").value.trim(); e.target.disabled = true; e.target.textContent = "erstelle …";
    try { await api("/api/ollama/create", {body: {model: dst, from: name, parameters, system: b("var-system").value}}); flash(`${dst} erstellt`); await loadAdmin(); showModel(dst); }
    catch (err) { b("var-err").textContent = err.message; e.target.disabled = false; e.target.textContent = "Variante erstellen"; }
  };
}
function paramFromModelfile(text, key) {
  const m = String(text || "").match(new RegExp("^" + key + "\\s+(\\S+)", "m"));
  return m ? m[1] : "";
}
async function loadPulls() {
  try { const r = await api("/api/ollama/pulls"); S.adm.pulls = r.pulls || []; S.adm.updating = !!r.updating; } catch (e) { return; }
  $("#update-all").disabled = S.adm.updating || !!(S.adm.models || {}).bench_running;
  const wasRunning = S.adm.pullsRunning, running = S.adm.updating || S.adm.pulls.some(j => /running|cancelling/.test(j.state));
  S.adm.pullsRunning = running;
  if (wasRunning && !running) loadAdmin();
  renderPulls();
}
const PULL_STATE = {running: ["läuft", "cyan"], cancelling: ["bricht ab", "amber"], cancelled: ["abgebrochen", "amber"], done: ["fertig", "green"], error: ["Fehler", "red"]};
function renderPulls() {
  const jobs = S.adm.pulls;
  $("#adm-pulls-panel").classList.toggle("hidden", !jobs.length);
  $("#adm-pulls").morphHTML = jobs.map(j => {
    const pct = j.total ? 100 * j.completed / j.total : (j.state === "done" ? 100 : 0);
    const [lbl, cls] = PULL_STATE[j.state] || [j.state, "dim"];
    const eta = j.state === "running" && j.rate > 0 && j.total ? secs((j.total - j.completed) / j.rate) : null;
    return `<div class="job"><div class="l1"><b>${esc(j.model)}</b><span class="c-${cls}">${lbl}</span><span class="st">${esc(j.error || j.status)}</span>
      ${j.state === "running" ? `<button class="iconbtn" data-cancel="${esc(j.model)}">Abbrechen</button>` : ""}</div>
      <div class="progress"><span style="width:${pct.toFixed(1)}%" class="${j.state === "error" ? "bg-red" : ""}"></span></div>
      <div class="l3"><span>${j.total ? bytes(j.completed) + " / " + bytes(j.total) : ""}</span><span>${j.total ? pct.toFixed(1) + " %" : ""}</span>
      <span>${j.state === "running" && isNum(j.rate) ? bytes(j.rate) + "/s" : ""}</span><span>${eta ? "noch " + eta : ""}</span></div></div>`;
  }).join("");
  $$("#adm-pulls [data-cancel]").forEach(b => b.onclick = async () => { await admPost("pull/cancel", {model: b.dataset.cancel}); loadPulls(); });
}
async function startPull() {
  const name = $("#pull-name").value.trim();
  if (!name) return;
  if (await admPost("pull", {model: name})) { $("#pull-name").value = ""; loadPulls(); }
}
$("#pull-start").onclick = startPull;
$("#update-all").onclick = async () => {
  const r = await admPost("update-all", {});
  if (r) { flash(`${r.count} Modelle werden geprüft …`); loadPulls(); }
};
$("#pull-name").addEventListener("keydown", e => { if (e.key === "Enter") startPull(); });
$("#pull-clear").onclick = async () => { await admPost("pull/clear", {}); loadPulls(); };
$("#adm-filter").oninput = e => { S.adm.filter = e.target.value; renderAdmin(); };
$("#adm-reload").onclick = loadAdmin;
$("#cfg-reload").onclick = () => loadConfig(true);

async function loadConfig(refresh) {
  try { S.adm.config = await api("/api/ollama/config" + (refresh ? "?refresh=1" : "")); } catch (e) { $("#cfg-body").innerHTML = `<div class="err pb">${esc(e.message)}</div>`; return; }
  renderConfig();
}
const envQuote = v => /^[A-Za-z0-9._:\/,@+=-]*$/.test(v) ? v : `"${v}"`;
function configSnippet(c, env) {
  const src = c.source || {}, entries = Object.entries(env).filter(([, v]) => v !== "");
  if (!entries.length) return "";
  if (src.kind === "docker") {
    const svc = src.compose_service || src.container || "ollama";
    const lines = src.compose_file
      ? [`# ${src.compose_file}, Service „${svc}“:`, `    environment:`, ...entries.map(([k, v]) => `      - ${k}=${v}`), "", "# anwenden:", `docker compose -f ${src.compose_file} up -d ${svc}`]
      : ["# Container mit diesen Variablen neu erstellen:", `docker run ... ${entries.map(([k, v]) => `-e ${k}=${envQuote(v)}`).join(" ")} ${src.image || "ollama/ollama"}`];
    return lines.join("\n");
  }
  const user = src.kind === "systemd" && src.scope === "user";
  return [`# ${user ? "systemctl --user edit ollama" : "sudo systemctl edit ollama"}`, "[Service]",
    ...entries.map(([k, v]) => `Environment="${k}=${v}"`), "", "# anwenden:", user ? "systemctl --user restart ollama" : "sudo systemctl restart ollama"].join("\n");
}
function renderConfig() {
  const c = S.adm.config; if (!c) return;
  const src = c.source;
  $("#cfg-src").textContent = src ? src.detail : "";
  const note = !c.local ? `<div class="note">Ollama läuft nicht auf diesem Rechner (${esc(S.status?.host || "")}); die Konfiguration ist von hier nicht lesbar.</div>`
    : !src ? `<div class="note">Kein Ollama-Dienst gefunden (Docker, systemd oder lesbarer Prozess). Werte unten sind Standardwerte.</div>`
    : !src.env_readable ? `<div class="note">Die Umgebung des Prozesses ist nicht lesbar (anderer Benutzer). Angezeigt werden Standardwerte.</div>` : "";
  const env = {}; c.settings.forEach(x => { const e = S.adm.edits[x.name]; const v = e !== undefined ? e : (x.value ?? ""); if (v !== "") env[x.name] = v; });
  const changed = c.settings.some(x => S.adm.edits[x.name] !== undefined && S.adm.edits[x.name] !== (x.value ?? ""));
  $("#cfg-body").innerHTML = `<div class="pb">${note}<div class="hint">Ollama liest diese Umgebungsvariablen beim Start. Ändern geht nur über den Dienst bzw. Container; llmtop erzeugt dafür das Snippet und schreibt selbst nichts.${src && src.files ? "<br>Gelesen aus: " + src.files.map(esc).join(", ") : ""}${src && src.models_path ? "<br>Modelle: " + esc(src.models_path) : ""}</div></div>
    <div class="tbl-wrap"><table class="envt"><thead><tr><th>Variable</th><th>Wert</th></tr></thead><tbody>${c.settings.map(x => {
      const e = S.adm.edits[x.name], chg = e !== undefined && e !== (x.value ?? "");
      return `<tr class="${chg ? "chg" : ""}"><td class="nm" title="${esc(x.help)}">${esc(x.name.replace(/^OLLAMA_/, ""))}<span class="h">${x.value != null ? `<span class="c-cyan">gesetzt</span>` : "Standard: " + esc(x.default)}</span></td>
        <td class="cur"><input type="text" data-env="${esc(x.name)}" aria-label="${esc(x.name)}" value="${esc(e !== undefined ? e : (x.value ?? ""))}" placeholder="${esc(x.default)}" spellcheck="false"><span class="h">${esc(x.help)}</span></td></tr>`;
    }).join("")}</tbody></table></div>
    ${c.other && c.other.length ? `<div class="pb hint">Weitere gesetzte Variablen: ${c.other.map(esc).join(", ")}</div>` : ""}
    <div class="pb"><div class="ph" style="padding:0 0 4px;border:0"><h2>${changed ? "Geänderte Konfiguration" : "Aktuelle Konfiguration"}</h2>
      <span class="right"><button class="iconbtn" id="cfg-reset"${changed ? "" : " disabled"}>zurücksetzen</button><button class="iconbtn" id="cfg-copy">kopieren</button></span></div>
      ${Object.keys(env).length ? `<div class="snip" id="cfg-snip">${esc(configSnippet(c, env))}</div>` : `<div class="hint">Keine Variablen gesetzt – alles Standard.</div>`}
      <div class="hint">Nach dem Neustart des Dienstes sind geladene Modelle entladen; laufende Anfragen brechen ab.</div></div>`;
  $$("#cfg-body [data-env]").forEach(i => i.onchange = () => {
    const x = c.settings.find(s => s.name === i.dataset.env), v = i.value.trim();
    if (v === (x.value ?? "")) delete S.adm.edits[x.name]; else S.adm.edits[x.name] = v;
    renderConfig();
  });
  if ($("#cfg-reset")) $("#cfg-reset").onclick = () => { S.adm.edits = {}; renderConfig(); };
  $("#cfg-copy").onclick = async () => {
    const snip = $("#cfg-snip"), btn = $("#cfg-copy"); if (!snip) return;
    let msg = "kopiert ✓";
    try { if (!navigator.clipboard || !isSecureContext) throw new Error("unsicher"); await navigator.clipboard.writeText(snip.textContent); }
    catch (e) {  // ohne HTTPS/localhost: Text markieren, damit Strg+C ihn kopiert
      const r = document.createRange(); r.selectNodeContents(snip); const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r);
      let copied = false; try { copied = document.execCommand("copy"); } catch (err) {}
      msg = copied ? "kopiert ✓" : "markiert – Strg+C";
    }
    btn.textContent = msg; setTimeout(() => { if ($("#cfg-copy")) $("#cfg-copy").textContent = "kopieren"; }, 2500);
  };
}

/* ---------------- Schleifen ---------------- */
// Selbstplanende Schleife: keine überlappenden Anfragen; bei Ausfall wachsender Abstand bis 30 s.
async function tick() {
  let ok = true;
  try { S.status = await api("/api/status"); } catch (e) { ok = false; }
  if (!ok) {
    S.fails = (S.fails || 0) + 1;
    document.body.classList.add("stale");
    $("#st-ollama").innerHTML = `<span class="dot err"></span>llmtop-Server nicht erreichbar${S.lastOk ? " · Werte von " + S.lastOk.toLocaleTimeString("de-DE") : ""}`;
    $("#st-ollama").title = "Neuer Versuch in " + Math.min(30, 2 ** Math.min(S.fails, 5)) + " s";
    setTimeout(tick, 1000 * Math.min(30, 2 ** Math.min(S.fails, 5)));
    return;
  }
  S.fails = 0; S.lastOk = new Date(); document.body.classList.remove("stale");
  setTimeout(tick, 1000);
  const st = S.status;
  renderHeader(st);
  if (S.tab === "monitor") { renderSystem(st); renderCurrentRun(st); renderModels(st); renderCharts(st); }
  if (S.tab === "bench" || st.bench_running || S.bench.lastRunning) pollBench();
  if (S.tab === "runs" && Date.now() - (S.histAt || 0) > 5000) loadHistory();
  if (S.tab === "ollama") { if (Date.now() - S.adm.lastLoad > 5000) loadAdmin(); if (S.adm.updating || S.adm.pulls.some(j => /running|cancelling/.test(j.state))) loadPulls(); }
}
labelFields(); setHdr();
let startTab = "monitor"; try { startTab = localStorage.getItem("llmtop-tab") || "monitor"; } catch (e) {}
tick(); setTab(["monitor", "runs", "bench", "ollama"].includes(startTab) ? startTab : "monitor");
</script>
</body>
</html>
"""
