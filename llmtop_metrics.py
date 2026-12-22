"""Run-Metriken, JSONL-Historie, Collector und Open-WebUI-Integration."""
import contextlib
import http.client
import hmac
import json
import logging
import math
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from llmtop_sources import EnergyMonitor

DEFAULT_COLLECTOR_URL = "http://127.0.0.1:11435"
DEFAULT_HISTORY_LIMIT = 500
DEFAULT_RUN_HISTORY_LIMIT = 2000
DEFAULT_RUN_MAX_AGE = 90.0
DEFAULT_FINAL_RUN_AGE = 10.0
MAX_COLLECTOR_BODY = 32 * 1024
ALLOWED_RUN_SOURCES = {"pi", "open-webui", "ollama-cli", "hermes", "bench", "legacy"}
HERMES_RUN_KINDS = {"main", "subagent", "auxiliary", "maintenance"}
HERMES_EXECUTION_SCOPES = {"local", "remote", "unknown"}
HERMES_PLATFORMS = {"cli", "tui", "gateway", "telegram", "cron", "acp", "webhook", "other"}
HERMES_ACTIVITIES = {"context_compaction", "title_generation", "moa", "vision", "approval", "plugin_side_question", "other"}
FINAL_RUN_EVENTS = {"completed", "error", "cancelled"}
RUN_FILE_LOCK = threading.RLock()
_HELD_FILE_LOCKS = {}


@contextlib.contextmanager
def run_file_lock(target):
    """Sperrt eine JSONL-Datei threadübergreifend und prozessübergreifend.

    TUI-Collector, `--chat`, `--bench` und ein eigenständiger Collector schreiben
    dieselben Dateien per Lesen-Ändern-Ersetzen. `fcntl.flock` auf eine
    Nachbardatei `<ziel>.lock` verhindert verlorene Einträge; die Sperre ist im
    selben Prozess wiedereintrittsfähig. Ohne `fcntl` oder bei nicht
    beschreibbarem Verzeichnis bleibt nur die Threadsperre (kein Abbruch).
    """
    with RUN_FILE_LOCK:
        lock_path = os.path.abspath(target) + ".lock"
        held = _HELD_FILE_LOCKS.get(lock_path)
        if held:
            held[1] += 1
            try:
                yield
            finally:
                held[1] -= 1
            return
        fd = None
        try:
            import fcntl
            os.makedirs(os.path.dirname(lock_path) or ".", mode=0o700, exist_ok=True)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except (ImportError, OSError) as exc:
            log.debug("Dateisperre nicht verfügbar: %s (%s)", lock_path, exc)
            if fd is not None:
                os.close(fd)
                fd = None
        _HELD_FILE_LOCKS[lock_path] = [fd, 1]
        try:
            yield
        finally:
            _HELD_FILE_LOCKS.pop(lock_path, None)
            if fd is not None:
                os.close(fd)
_WEBUI_ENERGY_MONITORS = {}
_WEBUI_ENERGY_LOCK = threading.RLock()

log = logging.getLogger(__name__)


def history_path():
    """Liefert den konfigurierbaren JSONL-Pfad ohne Verzeichnis anzulegen."""
    return os.environ.get(
        "LLMTOP_HISTORY_FILE",
        os.path.join(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")),
                     "llmtop", "history.jsonl"),
    )


def valid_number(value):
    """Endliche Zahl ab 0 (kein bool); sonst None. `Infinity`, `NaN` und Riesenwerte sind ungültig."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:  # Ganzzahl jenseits des float-Bereichs
        return None


def secret_equal(supplied, expected):
    """Vergleicht einen Header-Wert zeitkonstant; auch Nicht-ASCII-Zeichen führen nie zu einem Fehler."""
    return hmac.compare_digest(str(supplied or "").encode("latin-1", "replace"),
                               str(expected or "").encode("utf-8", "replace"))


def _utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError):
        return None


def run_path():
    return os.path.expanduser(os.environ.get(
        "LLMTOP_RUN_FILE", os.path.join(os.path.dirname(history_path()), "run.jsonl")))


def run_history_path():
    return os.path.expanduser(os.environ.get(
        "LLMTOP_RUN_HISTORY_FILE", os.path.join(os.path.dirname(history_path()), "runs.jsonl")))


def read_dotenv(path=".env"):
    """Liest einfache KEY=VALUE-Einträge einer .env-Datei als Dict."""
    values = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip()
                if value[:1] == value[-1:] and value[:1] in ("'", '"'):
                    value = value[1:-1]
                if key:
                    values[key] = value
    except (OSError, UnicodeError):
        pass
    return values


# Die `.env` des aktuellen Ordners kann aus einer fremden Quelle stammen (z. B. ein geklontes
# Repository). Übernommen werden deshalb nur diese Schlüssel; Programmpfade (`*_BIN`) zählen
# ausschließlich aus der Umgebung oder der eigenen `~/.config/llmtop/.env`.
DOTENV_KEYS = frozenset((
    "OLLAMA_HOST", "OPEN_WEBUI_URL", "OPEN_WEBUI_API_KEY",
    "LLMTOP_COLLECTOR_TOKEN", "LLMTOP_COLLECTOR_URL", "LLMTOP_COLLECTOR_BIND", "LLMTOP_COLLECTOR_PORT",
    "LLMTOP_OPEN_WEBUI_DB", "LLMTOP_GATEWAY_KEY", "LLMTOP_STRATA_URL", "LLMTOP_STRATA_KEY",
))
DOTENV_FILE_KEYS = frozenset(("LLMTOP_HISTORY_FILE", "LLMTOP_RUN_FILE", "LLMTOP_RUN_HISTORY_FILE",
                              "LLMTOP_BENCH_FILE"))


def load_dotenv(path=".env"):
    """Übernimmt bekannte Schlüssel einer .env, ohne die bestehende Umgebung zu überschreiben.

    Dateipfade gelten nur mit der Endung `.jsonl`, weil llmtop diese Dateien ersetzt.
    """
    for key, value in read_dotenv(path).items():
        if key in os.environ:
            continue
        if key in DOTENV_KEYS or (key in DOTENV_FILE_KEYS and value.endswith(".jsonl")):
            os.environ[key] = value
        else:
            log.debug(".env-Eintrag %s wird nicht übernommen", key)


def user_dotenv_path():
    """Eigene `.env` des Nutzers unter `$XDG_CONFIG_HOME/llmtop/` (gilt als vertrauenswürdig)."""
    config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(config_home, "llmtop", ".env")


def program_setting(name):
    """Programmpfad aus der Umgebung oder der eigenen `.env`, nie aus dem aktuellen Ordner."""
    return (os.environ.get(name) or read_dotenv(user_dotenv_path()).get(name) or "").strip()


def onboarding_config_path():
    return os.path.join(os.path.dirname(history_path()), "config.json")


def load_onboarding_config():
    try:
        with open(onboarding_config_path(), encoding="utf-8") as fh:
            value = json.load(fh)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def write_onboarding_config(config):
    """Schreibt die Onboarding-Konfiguration atomar und privat."""
    path = onboarding_config_path()
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".config-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(config, fh, ensure_ascii=False, separators=(",", ":"))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


# Zuordnung von .env-Schlüsseln zu Feldern der Onboarding-Konfiguration.
DOTENV_ONBOARDING_FIELDS = (
    ("OLLAMA_HOST", "ollama_url"),
    ("OPEN_WEBUI_URL", "open_webui_url"),
    ("OPEN_WEBUI_API_KEY", "open_webui_api_key"),
    ("LLMTOP_COLLECTOR_TOKEN", "collector_token"),
    ("LLMTOP_COLLECTOR_URL", "collector_url"),
    ("LLMTOP_COLLECTOR_BIND", "collector_bind"),
)


def dotenv_candidates():
    """Orte, an denen eine vorhandene .env automatisch übernommen wird."""
    return [".env", user_dotenv_path()]


def adopt_dotenv():
    """Übernimmt eine vorhandene .env beim Erststart in die Onboarding-Konfiguration.

    Voraussetzung ist ein `LLMTOP_COLLECTOR_TOKEN`; bereits gesetzte Felder der
    Konfiguration bleiben unverändert. Danach arbeitet llmtop in jedem
    Verzeichnis mit denselben Werten (und demselben Collector-Token).
    """
    config = load_onboarding_config()
    if config.get("completed_at"):
        return False
    for path in dotenv_candidates():
        values = read_dotenv(path)
        if values.get("LLMTOP_COLLECTOR_TOKEN"):
            break
    else:
        return False
    for env_key, field in DOTENV_ONBOARDING_FIELDS:
        if values.get(env_key) and field not in config:
            config[field] = values[env_key]
    config["completed_at"] = _utc_now()
    try:
        write_onboarding_config(config)
    except OSError:
        log.warning("Onboarding-Konfiguration aus .env konnte nicht gespeichert werden", exc_info=True)
        return False
    log.debug("Onboarding aus %s übernommen", path)
    return True


def onboarding_needed():
    """Prüft, ob das Onboarding laufen muss; übernimmt vorher eine vorhandene .env."""
    config = load_onboarding_config()
    if config.get("completed_at"):
        return False
    if adopt_dotenv():
        return False
    load_dotenv()
    return not all(os.environ.get(key) for key in (
        "OLLAMA_HOST", "OPEN_WEBUI_URL", "OPEN_WEBUI_API_KEY",
        "LLMTOP_COLLECTOR_TOKEN"))


def reset_onboarding_config():
    path = onboarding_config_path()
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    return True


def configured_ollama_host():
    load_dotenv()
    return os.environ.get("OLLAMA_HOST") or load_onboarding_config().get("ollama_url")


def configured_collector_bind():
    load_dotenv()
    return os.environ.get("LLMTOP_COLLECTOR_BIND") or load_onboarding_config().get("collector_bind")


def normalize_energy(value):
    """Validiert datensparsame Energie-Messdaten eines lokalen Runs."""
    if not isinstance(value, dict):
        return None
    result = {}
    for key in ("energy_j", "energy_incremental_j", "baseline_power_w", "duration_s"):
        item = valid_number(value.get(key))
        if item is not None:
            result[key] = float(item)
    for key in ("energy_source", "energy_scope"):
        item = value.get(key)
        if isinstance(item, str) and item:
            result[key] = item[:80]
    for key in ("measurement_started_at", "measurement_finished_at"):
        if _parse_time(value.get(key)):
            result[key] = value[key]
    samples = value.get("energy_sample_count")
    if isinstance(samples, int) and not isinstance(samples, bool) and samples >= 0:
        result["energy_sample_count"] = samples
    sources = []
    for item in value.get("sources", ()):
        if not isinstance(item, dict):
            continue
        source = item.get("source")
        scope = item.get("scope")
        energy = valid_number(item.get("energy_j"))
        count = item.get("samples")
        if (not isinstance(source, str) or not source or not isinstance(scope, str)
                or not scope or energy is None):
            continue
        entry = {"source": source[:80], "scope": scope[:120], "energy_j": float(energy)}
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            entry["samples"] = count
        sources.append(entry)
    if sources:
        result["sources"] = sources[:16]
    return result or None


def normalize_run(run, final=False):
    """Validiert Schema 1/2 und normalisiert auf das persistierte Schema 2."""
    if not isinstance(run, dict) or not isinstance(run.get("run_id"), str) or not run["run_id"]:
        return None
    if not isinstance(run.get("model"), str) or not run["model"]:
        return None
    schema = run.get("schema", 1)
    if schema not in (1, 2):
        return None
    event = str(run.get("event") or run.get("status") or "unknown")
    status = {"started": "running", "updated": "running"}.get(event, event)
    source = run.get("source", "legacy" if schema == 1 else None)
    if source not in ALLOWED_RUN_SOURCES:
        return None
    out = {"schema": 2, "run_id": run["run_id"], "source": source,
           "model": run["model"][:120], "status": status}
    if isinstance(run.get("source_run_id"), str) and run["source_run_id"]:
        out["source_run_id"] = run["source_run_id"].strip()[:120]
    identity_fields = (("session_id", "lineage_id", "parent_session_id")
                       if source == "hermes" else
                       ("session_id", "chat_id", "message_id"))
    for key in identity_fields:
        value = run.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()[:120]
    for key in ("started_at", "updated_at", "finished_at"):
        if _parse_time(run.get(key)):
            out[key] = run[key]
    for key in ("prompt_tokens", "prompt_cached_tokens", "output_tokens", "context_tokens", "context_limit",
                "load_duration_s", "prompt_eval_duration_s", "eval_duration_s",
                "total_duration_s", "first_token_duration_s", "tool_duration_s"):
        value = valid_number(run.get(key))
        if value is not None:
            out[key] = value
    if status == "running" and run.get("tokens_estimated") is True:
        out["tokens_estimated"] = True  # Zwischenstand; der Abschluss trägt die Zahlen des Servers
    # Alle Modellschritte eines Agentenlaufs; `output_tokens` ist nur die letzte Antwort (Pi).
    agent_tokens = valid_number(run.get("agent_output_tokens"))
    if agent_tokens is not None:
        out["agent_output_tokens"] = agent_tokens
    compactions = valid_number(run.get("compactions"))
    if compactions is not None and float(compactions).is_integer():
        out["compactions"] = int(compactions)
    for key in ("api_attempts", "api_errors", "tool_calls", "tool_errors"):
        value = valid_number(run.get(key))
        if value is not None and float(value).is_integer():
            out[key] = int(value)
    if source == "hermes":
        for key in ("run_kind", "platform", "activity", "execution_scope"):
            value = run.get(key)
            if not isinstance(value, str):
                continue
            value = value.strip().lower()[:120]
            if key == "run_kind" and value in HERMES_RUN_KINDS:
                out[key] = value
            elif key == "execution_scope" and value in HERMES_EXECUTION_SCOPES:
                out[key] = value
            elif key == "platform":
                out[key] = value if value in HERMES_PLATFORMS else "other"
            elif key == "activity":
                out[key] = value if value in HERMES_ACTIVITIES else "other"
    for source_key, target in (("prompt_eval_count", "prompt_tokens"),
                               ("eval_count", "output_tokens")):
        value = valid_number(run.get(source_key))
        if value is not None:
            out[target] = value
    for source_key, target in (("load_duration", "load_duration_s"),
                               ("prompt_eval_duration", "prompt_eval_duration_s"),
                               ("eval_duration", "eval_duration_s"),
                               ("total_duration", "total_duration_s")):
        value = duration_seconds(run.get(source_key))
        if value is not None:
            out[target] = value
    metadata_keys = ("status_detail", "context_limit_source", "provider", "provider_model")
    if source != "hermes":
        metadata_keys += ("error",)
    for key in metadata_keys:
        value = run.get(key)
        if isinstance(value, str) and value:
            # Provider-Metadaten bleiben klein und enthalten keine Inhalte.
            out[key] = value[:120]
    energy = normalize_energy(run.get("energy"))
    if energy:
        out["energy"] = energy
    if "context_tokens" not in out and "prompt_tokens" in out and "output_tokens" in out:
        out["context_tokens"] = out["prompt_tokens"] + out["output_tokens"]
    if status in FINAL_RUN_EVENTS and not _parse_time(out.get("finished_at")):
        # Finale Adapter-Ereignisse ohne Zeitstempel laufen ab Empfangszeit ab.
        out["finished_at"] = _utc_now()
    if final and status not in FINAL_RUN_EVENTS:
        return None
    return out


def read_jsonl(path):
    """Liest JSON-Objekte zeilenweise; beschädigte Zeilen (auch ungültiges UTF-8) entfallen."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    item = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(item, dict):
                    yield item
    except OSError:
        return


def write_jsonl(records, path):
    """Schreibt JSONL atomar mit privaten Dateirechten."""
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".llmtop-", dir=directory, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for item in records:
                    fh.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temporary, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
    except OSError as exc:
        log.warning("JSONL-Datei konnte nicht geschrieben werden: %s (%s)", path, exc)
        return False
    return True


def _merge_live_run(prior, update):
    """Erhält bekannte Tokenwerte bei unvollständigen Zwischenmeldungen."""
    merged = dict(prior)
    for key, value in update.items():
        # Einige Provider senden während eines Streams vorübergehend 0 statt
        # eines bereits gemeldeten Tokenstands. Ein solcher Platzhalter darf
        # den sichtbaren Fortschritt nicht zurücksetzen.
        if (key in ("prompt_tokens", "output_tokens", "context_tokens") and value == 0
                and isinstance(prior.get(key), (int, float)) and prior[key] > 0):
            continue
        merged[key] = value
    return normalize_run(merged) or update


def write_live_run(run, path=None):
    normalized = normalize_run(run)
    if not normalized:
        return False
    if not _parse_time(normalized.get("updated_at")):
        normalized["updated_at"] = _utc_now()
    target = os.path.expanduser(path or run_path())
    # Collector-Requests laufen parallel. Lesen, Ändern und Ersetzen muss
    # deshalb eine unteilbare Operation sein, sonst können Abschlüsse verloren
    # gehen und alte Runs in run.jsonl zurückbleiben.
    with run_file_lock(target):
        runs = {}
        for item in read_jsonl(target):
            candidate = item.get("run") if isinstance(item.get("run"), dict) else item
            candidate = normalize_run(candidate)
            if candidate:
                runs[(candidate["source"], candidate["run_id"])] = candidate
        key = (normalized["source"], normalized["run_id"])
        if normalized["status"] in FINAL_RUN_EVENTS:
            # Der letzte Abschluss bleibt als aktueller Run sichtbar, bis ein
            # neuer Run beginnt. Seine finalen Werte ersetzen Zwischenstände.
            prior = runs.get(key)
            if prior:
                normalized = _merge_live_run(prior, normalized)
            # Letzten Abschluss je Quelle behalten: Pi und Open WebUI dürfen
            # einander in der Live-Ansicht nie verdrängen.
            runs = {item_key: item for item_key, item in runs.items()
                    if item_key == key or item["status"] not in FINAL_RUN_EVENTS
                    or item["source"] != normalized["source"]}
            runs[key] = normalized
        else:
            # Zwischenmeldungen enthalten je nach Provider nur Teilwerte.
            # Bereits bekannte Tokenstände bleiben deshalb erhalten.
            prior = runs.get(key)
            runs[key] = _merge_live_run(prior, normalized) if prior else normalized
        records = [{"timestamp": item.get("updated_at") or item.get("started_at"), "run": item}
                   for item in sorted(runs.values(), key=lambda value: _parse_time(
                       value.get("updated_at") or value.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc))]
        return write_jsonl(records, target)


def load_run_events(path=None, max_age=DEFAULT_RUN_MAX_AGE,
                    final_max_age=DEFAULT_FINAL_RUN_AGE, limit=None):
    """Liest frische aktive und finale Runs aus der Live-Datei.

    Aktive Runs laufen nach dem letzten Heartbeat ab, finale Ergebnisse nach
    ihrer Abschlusszeit. Das Bereinigen erfolgt unter derselben Sperre und
    atomar wie das Schreiben der Live-Datei; die dauerhafte Run-History bleibt
    davon unberührt.
    """
    target = os.path.expanduser(path or run_path())
    with run_file_lock(target):
        runs = {}
        for item in read_jsonl(target):
            candidate = item.get("run") if isinstance(item.get("run"), dict) else item
            candidate = normalize_run(candidate)
            if candidate:
                runs[(candidate["source"], candidate["run_id"])] = candidate
        now = datetime.now(timezone.utc)
        fresh = {}
        for key, run in runs.items():
            final = run["status"] in FINAL_RUN_EVENTS
            stamp = _parse_time(run.get("finished_at") if final else
                                run.get("updated_at") or run.get("started_at"))
            if stamp:
                age = max(0.0, (now - stamp).total_seconds())
                if age > (final_max_age if final else max_age):
                    continue
                run["age_seconds"] = age
            elif not final:
                run["age_seconds"] = None
            fresh[key] = run
        if len(fresh) != len(runs):
            records = [{"timestamp": item.get("updated_at") or item.get("started_at"), "run": item}
                       for item in sorted(fresh.values(), key=lambda value: _parse_time(
                           value.get("updated_at") or value.get("finished_at") or value.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc))]
            write_jsonl(records, target)
        ordered = sorted(fresh.values(), key=lambda item: _parse_time(
            item.get("updated_at") or item.get("finished_at") or item.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc),
                         reverse=True)
        return ordered if limit is None else ordered[:max(0, int(limit))]


def _deduplicate_adapter_runs(runs):
    """Blendet Doppelmeldungen alter und neuer Open-WebUI-Adapter aus."""
    result = []
    for run in sorted(runs, key=lambda item: _parse_time(item.get("finished_at")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True):
        duplicate = next((prior for prior in result
                          if prior.get("source") == run.get("source") == "open-webui"
                          and prior.get("model") == run.get("model")
                          and abs((_parse_time(prior.get("finished_at")) - _parse_time(run.get("finished_at"))).total_seconds()) <= 1.0
                          and all(prior.get(key) == run.get(key) for key in
                                  ("prompt_tokens", "output_tokens", "context_tokens", "total_duration_s", "eval_duration_s"))
                          and (bool(prior.get("provider")) != bool(run.get("provider")))), None)
        if duplicate:
            continue
        result.append(run)
    return result


def load_run_history(path=None, limit=DEFAULT_RUN_HISTORY_LIMIT):
    """Liest finale Runs, dedupliziert per Quelle und Run-ID."""
    runs = {}
    for item in read_jsonl(os.path.expanduser(path or run_history_path())):
        run = normalize_run(item, final=True)
        if run:
            key = (run["source"], run["run_id"])
            prior = runs.get(key)
            if not prior or _parse_time(run["finished_at"]) >= _parse_time(prior["finished_at"]):
                runs[key] = run
    return _deduplicate_adapter_runs(list(runs.values()))[:limit]


def append_run_history(run, path=None, limit=DEFAULT_RUN_HISTORY_LIMIT):
    """Fügt einen finalen Run (oder eine Liste) dedupliziert zur begrenzten Run-Historie hinzu."""
    added = [normalize_run(item, final=True) for item in (run if isinstance(run, list) else [run])]
    added = [item for item in added if item]
    if not added:
        return False
    target = os.path.expanduser(path or run_history_path())
    with run_file_lock(target):
        runs = {(item["source"], item["run_id"]): item
                for item in load_run_history(target, limit=10 ** 9)}
        runs.update({(item["source"], item["run_id"]): item for item in added})
        records = sorted(runs.values(), key=lambda item: _parse_time(item["finished_at"]))[-max(1, int(limit)):]
        return write_jsonl(records, target)


def clear_run_history(path=None):
    """Leert ausschließlich die persistierte Run-History; der alte Stand bleibt als `<datei>.bak`.

    Lässt sich die Sicherung nicht schreiben, wird nichts gelöscht (Rückgabe False).
    """
    target = os.path.expanduser(path or run_history_path())
    with run_file_lock(target):
        records = list(read_jsonl(target))
        if records and not write_jsonl(records, target + ".bak"):
            return False
        return write_jsonl([], target)


def _token_value(run, key):
    return valid_number(run.get(key))


def energy_metrics(run):
    """Berechnet benchmarkfähige Energiekennzahlen aus einem finalen Run."""
    energy = run.get("energy") if isinstance(run, dict) else None
    gross = energy.get("energy_j") if isinstance(energy, dict) else None
    result = {"energy_j": gross, "energy_incremental_j": None,
              "joule_per_output_token": None, "joule_per_total_token": None,
              "joule_per_1000_output_tokens": None, "joule_per_1000_total_tokens": None}
    if not isinstance(energy, dict):
        return result
    incremental = energy.get("energy_incremental_j")
    result["energy_incremental_j"] = incremental if isinstance(incremental, (int, float)) else None
    # Die Energie gilt für den ganzen Lauf, also zählen die Tokens aller Modellschritte.
    output = _token_value(run, "agent_output_tokens") or _token_value(run, "output_tokens")
    total = total_tokens(run)
    if isinstance(gross, (int, float)) and output:
        result["joule_per_output_token"] = gross / output
        result["joule_per_1000_output_tokens"] = gross * 1000.0 / output
    if isinstance(gross, (int, float)) and total:
        result["joule_per_total_token"] = gross / total
        result["joule_per_1000_total_tokens"] = gross * 1000.0 / total
    return result


def token_rate(run):
    tokens = _token_value(run, "output_tokens")
    duration = _token_value(run, "eval_duration_s")
    if tokens is None or not duration:
        duration = _token_value(run, "total_duration_s")
    if tokens is None or not duration:
        duration = _token_value(run, "eval_duration")
    return tokens / duration if tokens is not None and duration else None


def total_tokens(run):
    prompt = _token_value(run, "prompt_tokens")
    output = _token_value(run, "output_tokens")
    if prompt is None or output is None:
        return None
    return prompt + output


def compact_tokens(value):
    if value is None:
        return "n/a"
    if value >= 1000:
        return f"{value / 1000:.1f}k"
    return f"{value:.0f}"


def duration_seconds(value):
    value = valid_number(value)
    return None if value is None else value / 1_000_000_000


def format_duration(seconds):
    """Formatiert Laufzeiten kompakt mit Minuten und optional Stunden."""
    if valid_number(seconds) is None:
        return "n/a"
    total = int(round(seconds))
    minutes, remainder = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {remainder:02d}s" if minutes else f"{remainder}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def source_label(source, provider=None):
    """Kurzlabel aus Clientquelle und optionalem Modellprovider."""
    label = {"pi": "Pi", "open-webui": "Open WebUI", "ollama-cli": "Ollama CLI",
             "hermes": "Hermes", "bench": "Bench", "legacy": "Legacy"}.get(source, source or "?")
    return f"{label}/{provider}" if provider else label


def run_source_label(run):
    """Zeigt bei Hermes/custom den bekannten Modellnamen im Quellenfeld."""
    if not isinstance(run, dict):
        return source_label(None)
    provider = run.get("provider")
    if (run.get("source") == "hermes" and
            str(provider or "").casefold() == "custom"):
        model = run.get("provider_model") or run.get("model")
        if isinstance(model, str) and model.strip() and model.casefold() not in {"custom", "unknown"}:
            provider = model.strip()
    return source_label(run.get("source"), provider)


def cloud_model_family(provider, model=None):
    """Ordnet Cloud-Provider einer bekannten Modellfamilie zu (Claude, ChatGPT)."""
    provider = str(provider or "").strip().casefold()
    model = str(model or "").strip().casefold()
    if provider == "ollama":
        return None
    if provider == "anthropic" or "claude" in model:
        return "Claude"
    if (provider.startswith("openai") or provider == "azure-openai-responses"
            or model.startswith(("gpt-", "chatgpt", "codex", "o1", "o3", "o4"))):
        return "ChatGPT"
    return None


def pi_cloud_models(runs, local_models=()):
    """Fasst die aktuell in Pi verwendeten Cloud-Modelle zusammen.

    Grundlage sind ausschließlich die vorhandenen Pi-Runs (aktiv oder letzter
    Abschluss); Ollama-Modelle und Namen aus `/api/ps` gelten als lokal.
    """
    local = {str(item.get("name") or item.get("model") or "").casefold()
             for item in local_models or () if isinstance(item, dict)}
    models = {}
    for run in runs or ():
        if not isinstance(run, dict) or run.get("source") != "pi":
            continue
        provider = str(run.get("provider") or "").strip()
        model = str(run.get("model") or "").strip()
        if (not model or model.casefold() == "unknown"
                or provider.casefold() in ("ollama", "")
                or model.casefold() in local):
            continue
        key = (provider.casefold(), model.casefold())
        entry = models.setdefault(key, {
            "model": model, "provider": provider,
            "family": cloud_model_family(provider, model),
            "active": False, "context_limit": None, "sessions": set()})
        if run.get("status") not in FINAL_RUN_EVENTS:
            entry["active"] = True
        limit = run.get("context_limit")
        if isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0:
            entry["context_limit"] = int(limit)
        entry["sessions"].add(run.get("session_id") or run.get("run_id"))
    result = []
    for entry in models.values():
        entry["sessions"] = len(entry["sessions"])
        result.append(entry)
    return sorted(result, key=lambda item: (not item["active"], item["family"] or "~",
                                            item["model"].casefold()))


def cloud_model_text(entry):
    """Einzeilige Textdarstellung eines Pi-Cloud-Modells für `--once`."""
    label = entry.get("family") or entry.get("provider") or "Cloud"
    limit = entry.get("context_limit")
    return (f"Pi-Cloud-Modell {entry.get('model', '?')}  {label}/{entry.get('provider') or '?'}"
            f"  ctx {limit if limit else 'n/a'}  {'aktiv' if entry.get('active') else 'bereit'}")


RUN_IDENTITY_FIELDS = ("session_id", "chat_id", "message_id")
RUN_IDENTITY_LABELS = {"session_id": "Session", "chat_id": "Chat", "message_id": "Nachricht",
                       "source_run_id": "Quelle"}


def run_identity(run):
    """Liefert die stärkste gruppierbare Identität eines Runs."""
    if not isinstance(run, dict):
        return None, None
    if run.get("source") == "hermes":
        kind = run.get("run_kind")
        fields = (("session_id", "lineage_id") if kind == "subagent" else
                  ("source_run_id", "session_id") if kind in ("auxiliary", "maintenance") else
                  ("lineage_id", "session_id"))
        for field in fields:
            value = run.get(field)
            if isinstance(value, str) and value.strip():
                return field, value.strip()
        return None, None
    # Open WebUI kann dieselbe Browser-Session für mehrere Chats melden. Der
    # Chat ist deshalb die fachliche Gruppe; die Session dient nur als Fallback.
    fields = (("chat_id", "session_id", "message_id")
              if run.get("source") == "open-webui" else RUN_IDENTITY_FIELDS)
    for field in fields:
        value = run.get(field)
        if isinstance(value, str) and value.strip():
            return field, value.strip()
    return None, None


def run_group_key(run):
    """Liefert eine quelleninterne Gruppierungskennung ohne Identitäten zu raten."""
    field, value = run_identity(run)
    if field and value:
        return field, value
    return "run_id", str(run.get("run_id", ""))


def run_identity_label(run):
    """Liefert eine kurze, nicht-invasive Kennung für die Live-Anzeige."""
    field, value = run_identity(run)
    if field and value:
        # Bei den fachlichen Gruppenkennungen reicht der erste UUID-Block;
        # die redundanten Begriffe Session und Chat stehen nicht in der Zeile.
        if field in ("session_id", "lineage_id", "chat_id"):
            return value.split("-", 1)[0][:12]
        return f"{RUN_IDENTITY_LABELS.get(field, field)} {value[:8]}"
    run_id = str(run.get("run_id", "?")) if isinstance(run, dict) else "?"
    return f"Run {run_id[:8]}"


def run_metric_detail(run):
    total = total_tokens(run)
    rate = token_rate(run)
    if total is None:
        return "Tokens: warten auf Provider · Tok/s: n/a"
    token_text = (f"Tokens: {compact_tokens(total)} "
                  f"(Prompt {compact_tokens(_token_value(run, 'prompt_tokens'))}, "
                  f"Ausgabe {compact_tokens(_token_value(run, 'output_tokens'))})")
    if run.get("source") == "hermes":
        token_text += " · Agenten-Summe"
    return f"{token_text} · {rate:.1f} Tok/s" if rate is not None else f"{token_text} · Tok/s: n/a"


def prefill_rate(run):
    """Berechnet die echte Prompt-/Prefill-Rate ohne Schätzung.

    Token aus dem Prompt-Cache zählen nicht mit: Sie wurden nicht verarbeitet. Kam fast der
    ganze Prompt aus dem Cache, sagt der Rest nichts über die Geschwindigkeit aus (None).
    """
    tokens = _token_value(run, "prompt_tokens")
    duration = _token_value(run, "prompt_eval_duration_s")
    if tokens is None or not duration:
        return None
    cached = _token_value(run, "prompt_cached_tokens") or 0
    if cached and tokens - cached < max(16, 0.5 * tokens):
        return None
    return (tokens - cached) / duration


def format_seconds(seconds):
    """Formatiert technische Laufzeiten als Sekunden oder Minuten."""
    if valid_number(seconds) is None:
        return "n/a"
    if seconds < 60:
        if seconds < 10:
            return f"{seconds:.2f}s"
        return f"{seconds:.1f}s"
    total = int(round(seconds))
    minutes, remainder = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {remainder:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def run_timing_detail(run):
    """Lesbare Prefill-/TTFT-Zusammenfassung für Snapshot und History."""
    prefill = _token_value(run, "prompt_eval_duration_s")
    rate = prefill_rate(run)
    ttft = _token_value(run, "first_token_duration_s")
    prefill_text = format_seconds(prefill)
    if rate is not None:
        prefill_text += f" / {compact_tokens(rate)} Tok/s"
    return f"Prefill {prefill_text} · TTFT {format_seconds(ttft)}"


def prefill_cell(run):
    """Dauerzelle ohne Label für die Prefill-Spalte."""
    return format_seconds(_token_value(run, "prompt_eval_duration_s"))


def ttft_cell(run):
    """Dauerzelle ohne Label für die TTFT-Spalte."""
    return format_seconds(_token_value(run, "first_token_duration_s"))


def context_values(run, model=None):
    used = _token_value(run, "context_tokens")
    limit = _token_value(run, "context_limit")
    if limit is None and model:
        limit = model.get("context_length")
    if not isinstance(limit, (int, float)) or isinstance(limit, bool) or limit <= 0:
        limit = None
    pct = min(100.0, 100.0 * used / limit) if used is not None and limit else None
    return used, limit, pct


def context_text(run, model=None):
    used, limit, pct = context_values(run, model)
    if used is None:
        return "Kontext: warten auf Provider"
    if limit is None:
        return f"Kontext {compact_tokens(used)}/n/a"
    suffix = " · über Limit" if used > limit else f" ({pct:.0f} %)"
    label = "letzter Kontext" if run.get("source") == "hermes" else "Kontext"
    return f"{label} {compact_tokens(used)}/{compact_tokens(limit)}{suffix}"


HISTORY_COLUMNS = ("zeit", "quelle", "modell", "status", "tokens", "komp", "kontext", "rate", "dauer")
HISTORY_COLUMN_LABELS = {
    "zeit": "Zeit", "quelle": "Quelle", "modell": "Modell", "status": "Status",
    "tokens": "Tokens", "komp": "Komp.", "kontext": "Kontext", "rate": "Tok/s", "dauer": "Dauer",
    "prefill": "PREF", "ttft": "TTFT", "wh": "Verbrauch",
}


def history_sort_value(run, column):
    """Liefert einen stabil vergleichbaren Sortierwert; fehlende Werte folgen zuletzt."""
    if column == "zeit":
        value = _parse_time(run.get("finished_at"))
        return (value is None, value or datetime.min.replace(tzinfo=timezone.utc))
    if column == "quelle":
        return (False, run_source_label(run).casefold())
    if column == "modell":
        return (False, str(run.get("model", "")).casefold())
    if column == "status":
        return (False, str(run.get("status", "")).casefold())
    if column == "tokens":
        value = total_tokens(run)
        return (value is None, value if value is not None else 0)
    if column == "komp":
        value = _token_value(run, "compactions")
        return (value is None, value if value is not None else 0)
    if column == "kontext":
        used, limit, _pct = context_values(run)
        value = 100.0 * used / limit if used is not None and limit else None
        return (value is None, value if value is not None else 0)
    if column == "rate":
        value = token_rate(run)
        return (value is None, value if value is not None else 0)
    if column == "dauer":
        value = _token_value(run, "total_duration_s")
        return (value is None, value if value is not None else 0)
    raise ValueError(f"unbekannte History-Spalte: {column}")


def sort_run_history(runs, column="zeit", descending=True):
    """Sortiert Runs stabil; gleiche Werte bleiben nach Zeit und ID eindeutig."""
    if column not in HISTORY_COLUMNS:
        column = "zeit"
    present = [run for run in runs if not history_sort_value(run, column)[0]]
    missing = [run for run in runs if history_sort_value(run, column)[0]]
    present.sort(key=lambda run: (history_sort_value(run, column)[1],
                                  _parse_time(run.get("finished_at")) or datetime.min.replace(tzinfo=timezone.utc),
                                  str(run.get("run_id", ""))), reverse=descending)
    missing.sort(key=lambda run: (_parse_time(run.get("finished_at")) or datetime.min.replace(tzinfo=timezone.utc),
                                  str(run.get("run_id", ""))), reverse=True)
    return present + missing


def history_header_label(column, active_column, descending):
    """Markiert die aktive Sortierspalte direkt mit einem kleinen Pfeil."""
    label = HISTORY_COLUMN_LABELS[column]
    return label + ("▾" if descending else "▴") if column == active_column else label


def history_context_cell(run, model=None):
    """Kompakte Kontextzelle mit Prozentwert vor Verbrauch und Limit."""
    used, limit, _pct = context_values(run, model)
    if used is None:
        return "n/a"
    if limit is None:
        return f"n/a {compact_tokens(used)}/n/a"
    pct = 100.0 * used / limit
    return f"{pct:.0f}% {compact_tokens(used)}/{compact_tokens(limit)}"


def model_for_run(run, models):
    """Liefert das aktuell von Ollama gemeldete Modell zum Run."""
    name = run.get("model") if isinstance(run, dict) else None
    return next((model for model in models or []
                 if isinstance(model, dict) and
                 (model.get("name") == name or model.get("model") == name)), None)


BACKFILL_MAX_AGE = 600.0  # Sekunden: ältere Runs können mit einem anderen Limit gelaufen sein


def backfill_context_limits(runs, models):
    """Übernimmt das von /api/ps gelieferte Modelllimit in laufende und gerade beendete Runs.

    Ältere Runs bleiben unverändert: Das heutige Limit sagt nichts über ihren damaligen
    Kontext. Alle Ergänzungen landen in einem einzigen Schreibvorgang.
    """
    now, changed = datetime.now(timezone.utc), []
    for run in runs:
        if _token_value(run, "context_limit") is not None:
            continue
        model = model_for_run(run, models)
        limit = valid_number(model.get("context_length")) if model else None
        if not limit:
            continue
        final = run.get("status") in FINAL_RUN_EVENTS
        if final:
            finished = _parse_time(run.get("finished_at"))
            if finished is None or (now - finished).total_seconds() > BACKFILL_MAX_AGE:
                continue
        run["context_limit"] = limit
        run["context_limit_source"] = "model"
        if final:
            changed.append(run)
    if changed:
        append_run_history(changed)
    return runs


def run_metadata_detail(run):
    """Kompakte Hermes-Metadaten für --once und History-Zeilen."""
    if not isinstance(run, dict) or run.get("source") != "hermes":
        return ""
    parts = [str(run.get("run_kind", "main")), str(run.get("platform", "other"))]
    if run.get("activity"):
        parts.append(str(run["activity"]))
    parts.append(f"API {int(_token_value(run, 'api_attempts') or 0)}/{int(_token_value(run, 'api_errors') or 0)}")
    parts.append(f"Tools {int(_token_value(run, 'tool_calls') or 0)}/{int(_token_value(run, 'tool_errors') or 0)}")
    if run.get("parent_session_id"):
        parts.append(f"Eltern {str(run['parent_session_id'])[:12]}")
    return "Hermes " + " · ".join(parts)


def format_run_line(run, prefix="", model=None):
    """Einheitliche Darstellung für aktuelle Runs, History und --once."""
    metadata = run_metadata_detail(run)
    suffix = f" · {metadata}" if metadata else ""
    return f"{prefix}{run_metric_detail(run)} · {run_timing_detail(run)} · {context_text(run, model)}{suffix}"


def _usage_metrics(value):
    if not isinstance(value, dict):
        return {}
    usage = value.get("usage") if isinstance(value.get("usage"), dict) else value
    result = {}
    aliases = (("input_tokens", "prompt_tokens"), ("prompt_tokens", "prompt_tokens"),
               ("prompt_eval_count", "prompt_tokens"), ("output_tokens", "output_tokens"),
               ("completion_tokens", "output_tokens"), ("eval_count", "output_tokens"))
    for source, target in aliases:
        item = valid_number(usage.get(source))
        if item is not None:
            result[target] = item
    for source, target in (("eval_duration", "eval_duration_s"),
                           ("total_duration", "total_duration_s")):
        item = duration_seconds(usage.get(source))
        if item is not None:
            result[target] = item
    return result


class OpenWebUIFinalMetricsReader:
    """Liest nur explizit konfigurierte finale Usage aus einer Open-WebUI-DB."""
    def __init__(self, path=None):
        self.path = os.path.expanduser(path or os.environ.get("LLMTOP_OPEN_WEBUI_DB", ""))

    def read(self, model, started_at=None, message_id=None):
        if not self.path or not os.path.isfile(self.path):
            return {}
        try:
            with sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=0.5) as db:
                if message_id:
                    rows = db.execute("SELECT usage FROM chat_message WHERE id=?", (message_id,)).fetchall()
                else:
                    start = int((_parse_time(started_at).timestamp() if _parse_time(started_at) else 0) * 1000)
                    rows = db.execute(
                        "SELECT usage FROM chat_message WHERE model_id=? AND done=1 "
                        "AND updated_at>=? ORDER BY updated_at DESC LIMIT 2", (model, start)).fetchall()
                candidates = [_usage_metrics(json.loads(row[0])) for row in rows if row[0]]
                candidates = [item for item in candidates if item]
                return candidates[0] if len(candidates) == 1 else {}
        except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
            return {}


def _energy_monitor_enabled(run):
    """Erlaubt Energie-Messungen für bekannte lokale Inferenzpfade."""
    if not isinstance(run, dict):
        return False
    if run.get("source") == "open-webui":
        return True
    if run.get("source") == "hermes":
        return run.get("execution_scope") == "local"
    return (run.get("source") == "pi" and
            str(run.get("provider", "")).casefold() == "ollama")


def _prune_webui_energy_monitors():
    """Beendet Energie-Sampler verwaister instrumentierter Runs."""
    cutoff = time.monotonic() - DEFAULT_RUN_MAX_AGE
    stale = []
    with _WEBUI_ENERGY_LOCK:
        for key, (monitor, last_seen) in list(_WEBUI_ENERGY_MONITORS.items()):
            if last_seen < cutoff:
                stale.append(_WEBUI_ENERGY_MONITORS.pop(key)[0])
    for monitor in stale:
        try:
            monitor.stop()
        except Exception as exc:
            log.debug("WebUI-Energiesampler konnte nicht beendet werden: %s", exc)


def _start_webui_energy_monitor(run):
    key = (run["source"], run["run_id"])
    with _WEBUI_ENERGY_LOCK:
        if key in _WEBUI_ENERGY_MONITORS:
            _WEBUI_ENERGY_MONITORS[key] = (_WEBUI_ENERGY_MONITORS[key][0], time.monotonic())
            return
        try:
            monitor = EnergyMonitor().start()
        except Exception as exc:
            log.debug("WebUI-Energiesampler konnte nicht gestartet werden: %s", exc)
            return
        _WEBUI_ENERGY_MONITORS[key] = (monitor, time.monotonic())


def _touch_webui_energy_monitor(run):
    key = (run["source"], run["run_id"])
    with _WEBUI_ENERGY_LOCK:
        item = _WEBUI_ENERGY_MONITORS.get(key)
        if item:
            _WEBUI_ENERGY_MONITORS[key] = (item[0], time.monotonic())


def _finish_webui_energy_monitor(run):
    key = (run["source"], run["run_id"])
    with _WEBUI_ENERGY_LOCK:
        item = _WEBUI_ENERGY_MONITORS.pop(key, None)
    if not item:
        return None
    try:
        return item[0].stop()
    except Exception as exc:
        log.debug("WebUI-Energiesampler konnte nicht beendet werden: %s", exc)
        return None


def _snapshot_webui_energy_monitor(run):
    key = (run["source"], run["run_id"])
    with _WEBUI_ENERGY_LOCK:
        item = _WEBUI_ENERGY_MONITORS.get(key)
    if not item:
        return None
    try:
        return item[0].snapshot()
    except Exception as exc:
        log.debug("WebUI-Energiesampler konnte nicht gelesen werden: %s", exc)
        return None


def _backfill_webui_context(run):
    """Übernimmt den letzten bekannten Kontext desselben WebUI-Chats."""
    if run.get("source") != "open-webui" or _token_value(run, "context_tokens") is not None:
        return run
    group = run_group_key(run)
    candidates = [item for item in load_run_events(limit=DEFAULT_RUN_HISTORY_LIMIT)
                  if item.get("source") == "open-webui"
                  and item.get("run_id") != run.get("run_id")
                  and run_group_key(item) == group]
    candidates.extend(item for item in load_run_history(limit=DEFAULT_RUN_HISTORY_LIMIT)
                      if item.get("source") == "open-webui"
                      and item.get("run_id") != run.get("run_id")
                      and run_group_key(item) == group)
    if not candidates:
        return run
    prior = max(candidates, key=lambda item: _parse_time(
        item.get("finished_at") or item.get("updated_at") or item.get("started_at"))
        or datetime.min.replace(tzinfo=timezone.utc))
    for key in ("context_tokens", "context_limit", "context_limit_source"):
        if key in prior and key not in run:
            run[key] = prior[key]
    return run


def process_run_event(event):
    """Validiert ein Collector-Ereignis und aktualisiert Live- und History-Datei."""
    _prune_webui_energy_monitors()
    run = normalize_run(event)  # liefert bei Listen, Texten usw. None
    if not run or event.get("schema") != 2 or event.get("event") not in {
            "started", "updated", "completed", "error", "cancelled"}:
        log.debug("Collector-Ereignis abgelehnt: ungültiges Schema oder Ereignis")
        return False
    now = _utc_now()
    if event["event"] == "started" and not _parse_time(run.get("started_at")):
        return False
    if event["event"] == "started":
        run = _backfill_webui_context(run)
    if _energy_monitor_enabled(run):
        if event["event"] == "started":
            _start_webui_energy_monitor(run)
        else:
            # Hermes kann die Route erst beim ersten API-Versuch kennen.
            _start_webui_energy_monitor(run)
            _touch_webui_energy_monitor(run)
            energy = _snapshot_webui_energy_monitor(run)
            if energy:
                run["energy"] = energy
    run.setdefault("updated_at", now)
    if run["status"] in FINAL_RUN_EVENTS:
        run.setdefault("finished_at", now)
        # Finale Adapter-Ereignisse duerfen nur die am Ende verfuegbaren Werte
        # enthalten. Bereits bekannte Start-/Kontextdaten bleiben erhalten.
        prior = next((item for item in load_run_events(limit=DEFAULT_RUN_HISTORY_LIMIT)
                      if item["source"] == run["source"] and item["run_id"] == run["run_id"]), None)
        if prior:
            merged = dict(prior)
            merged.update(run)
            run = normalize_run(merged) or run
        missing = {key for key in ("prompt_tokens", "output_tokens", "eval_duration_s") if key not in run}
        if missing and run.get("source") == "open-webui":
            run.update({key: value for key, value in OpenWebUIFinalMetricsReader().read(
                run.get("model"), run.get("started_at"), run.get("source_run_id")).items()
                       if key in missing})
        # Ein lokaler Hermes-Run behält seine Messung auch nach einem
        # späteren Wechsel auf eine entfernte Route bis zum Abschluss.
        if _energy_monitor_enabled(run) or run.get("source") == "hermes":
            energy = _finish_webui_energy_monitor(run)
            if energy:
                run["energy"] = energy
        if not append_run_history(run):
            return False
    return write_live_run(run)


def collector_config():
    load_dotenv()
    token = os.environ.get("LLMTOP_COLLECTOR_TOKEN", "")
    url = os.environ.get("LLMTOP_COLLECTOR_URL", "")
    if not token:
        setup = load_onboarding_config()
        token = setup.get("collector_token", "")
        url = setup.get("collector_url", url)
    if not token:
        try:
            with open(pi_adapter_state_path(), encoding="utf-8") as fh:
                state = json.load(fh)
            token = state.get("collector_token", "")
            url = state.get("collector_url", url)
        except (OSError, ValueError, TypeError):
            pass
    return token, url or DEFAULT_COLLECTOR_URL


def pi_adapter_state_path():
    """Privater Laufzeitpfad für die globale Pi-Erweiterung."""
    return os.path.join(os.path.dirname(history_path()), "pi-collector.json")


def collector_listen_address(bind=None, port=None):
    """Ermittelt die Listen-Adresse, ohne den sicheren Loopback-Default zu ändern."""
    load_dotenv()
    bind = bind or os.environ.get("LLMTOP_COLLECTOR_BIND", "127.0.0.1")
    raw_port = port if port is not None else os.environ.get("LLMTOP_COLLECTOR_PORT", "11435")
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        raise ValueError("LLMTOP_COLLECTOR_PORT muss eine Zahl sein")
    if not 1 <= port <= 65535:
        raise ValueError("Collector-Port außerhalb 1..65535")
    return bind, port


class QuietHTTPServer(ThreadingHTTPServer):
    """HTTP-Server, dessen Verbindungsfehler ins Log statt auf stderr gehen (dort läuft die TUI)."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        log.debug("HTTP-Anfrage von %s abgebrochen", client_address, exc_info=True)


def collector_handler(token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "llmtop-collector"
        sys_version = ""
        # Begrenzt hängende oder unvollständige Requests (Socket-Timeout je Verbindung).
        timeout = 10

        def log_message(self, _format, *_args):
            return

        def _reply(self, code):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            # Eigene Adapterwege verhindern Quellverwechslungen. Der alte
            # generische Pfad bleibt für den kompatiblen Ollama-CLI-Modus.
            expected_source = {"/v1/runs/pi": "pi",
                               "/v1/runs/open-webui": "open-webui",
                               "/v1/runs/hermes": "hermes",
                               "/v1/runs": None}.get(self.path)
            if self.path not in ("/v1/runs", "/v1/runs/pi", "/v1/runs/open-webui", "/v1/runs/hermes"):
                self._reply(400)
                return
            supplied = self.headers.get("Authorization", "")
            if not secret_equal(supplied, "Bearer " + token):
                self._reply(401)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._reply(400)
                return
            if length <= 0 or length > MAX_COLLECTOR_BODY:
                self._reply(413 if length > MAX_COLLECTOR_BODY else 400)
                return
            try:
                event = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, RecursionError):
                self._reply(400)
                return
            if not isinstance(event, dict) or (expected_source and event.get("source") != expected_source):
                self._reply(400)
                return
            self._reply(202 if process_run_event(event) else 400)

    return Handler


def open_webui_gateway():
    """Liest ausschließlich die private Gateway-Adresse des Open-WebUI-Netzes."""
    try:
        result = subprocess.run(
            ["docker", "inspect", "open-webui", "--format", "{{json .NetworkSettings.Networks}}"],
            capture_output=True, text=True, timeout=3, check=True)
        networks = json.loads(result.stdout)
        gateways = {item.get("Gateway") for item in networks.values() if item.get("Gateway")}
        return sorted(gateways)[0] if len(gateways) == 1 else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


class CollectorService:
    """Gemeinsam genutzter Collector für Dienstmodus und TUI."""
    def __init__(self, bind=None, port=None, token=None):
        self.token = token if token is not None else collector_config()[0]
        self.bind, self.port = collector_listen_address(bind, port)
        self.addresses = []
        self.servers = []
        self.error = None

    def start(self):
        if not self.token and os.environ.get("LLMTOP_COLLECTOR_INSECURE") != "1":
            self.error = "nicht konfiguriert"
            return False
        addresses = [self.bind]
        gateway = open_webui_gateway()
        if self.bind == "127.0.0.1" and gateway and gateway not in addresses:
            addresses.append(gateway)
        for index, address in enumerate(addresses):
            try:
                self.servers.append(QuietHTTPServer((address, self.port), collector_handler(self.token)))
                self.addresses.append(address)
            except OSError as exc:
                if index:
                    # Zusatzadressen (Docker-Gateway) sind optional: ihr Fehlen
                    # darf den bereits gebundenen Loopback-Collector nicht stoppen.
                    log.warning("Collector-Zusatzadresse %s nicht verfügbar: %s", address, exc)
                    continue
                self.error = "extern/Port belegt" if getattr(exc, "errno", None) == 98 else f"Fehler: {exc}"
                log.warning("Collector konnte nicht starten: %s", exc)
                self.stop()
                return False
        for server in self.servers:
            log.debug("Collector lauscht auf %s:%s", server.server_address[0], server.server_address[1])
            threading.Thread(target=server.serve_forever, daemon=True).start()
        return True

    def stop(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        self.servers.clear()

    def status(self):
        if self.servers:
            return "aktiv · " + ", ".join(self.addresses)
        return self.error or "nicht aktiv"


def run_collector(bind=None, port=None):
    service = CollectorService(bind, port)
    if not service.start():
        if service.error == "nicht konfiguriert":
            raise ValueError("LLMTOP_COLLECTOR_TOKEN fehlt (.env oder Umgebung)")
        raise OSError(service.error)
    for address in service.addresses:
        print(f"llmtop Collector lauscht auf http://{address}:{service.port}/v1/runs", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()


def emit_run_event(path):
    token, url = collector_config()
    if not token:
        raise ValueError("LLMTOP_COLLECTOR_TOKEN fehlt (.env oder Umgebung)")
    with (sys.stdin if path == "-" else open(path, encoding="utf-8")) as fh:
        event = json.load(fh)
    endpoint = {"pi": "/v1/runs/pi", "open-webui": "/v1/runs/open-webui",
                "hermes": "/v1/runs/hermes"}.get(event.get("source"), "/v1/runs")
    request = urllib.request.Request(
        url.rstrip("/") + endpoint, data=json.dumps(event).encode("utf-8"),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(request, timeout=2.0) as response:
        return response.status == 202


def _stream_has_first_token(item, endpoint):
    """Erkennt das erste nichtleere Modell-Delta im Ollama-Stream."""
    if not isinstance(item, dict):
        return False
    if endpoint == "/api/generate":
        return isinstance(item.get("response"), str) and bool(item["response"])
    message = item.get("message")
    if not isinstance(message, dict):
        return False
    for key in ("content", "thinking"):
        if isinstance(message.get(key), str) and message[key]:
            return True
    tool_calls = message.get("tool_calls")
    return isinstance(tool_calls, list) and bool(tool_calls)


def _stream_text_length(item):
    """Zeichenzahl der Modellausgabe eines Stream-Stücks (Text, Denken, Werkzeugaufrufe)."""
    message = item.get("message") if isinstance(item.get("message"), dict) else {}
    size = sum(len(text) for text in (message.get("content"), message.get("thinking"), item.get("response"))
               if isinstance(text, str))
    calls = message.get("tool_calls")
    return size + (len(json.dumps(calls, default=str)) if isinstance(calls, list) and calls else 0)


def final_run(run, response=None, error=None, energy=None):
    """Erzeugt aus der finalen Ollama-Antwort ein persistierbares Run-Ereignis."""
    result = dict(run)
    options = run.get("options") if isinstance(run.get("options"), dict) else {}
    num_ctx = options.get("num_ctx")
    if isinstance(num_ctx, (int, float)) and not isinstance(num_ctx, bool) and num_ctx > 0:
        result["context_limit"] = num_ctx
        result["context_limit_source"] = "request"
    result["finished_at"] = _utc_now()
    result["updated_at"] = result["finished_at"]
    if energy:
        result["energy"] = energy
    if error:
        result["status"] = "error"
        result["error"] = str(error)
        return result
    result["status"] = "completed"
    response = response or {}
    for source, target in (("prompt_eval_count", "prompt_tokens"),
                           ("prompt_eval_cached_count", "prompt_cached_tokens"),
                           ("eval_count", "output_tokens")):
        value = valid_number(response.get(source))
        if value is not None:
            result[target] = value
    for source, target in (("load_duration", "load_duration_s"),
                           ("prompt_eval_duration", "prompt_eval_duration_s"),
                           ("eval_duration", "eval_duration_s"),
                           ("total_duration", "total_duration_s")):
        value = duration_seconds(response.get(source))
        if value is not None:
            result[target] = value
    if "prompt_tokens" in result and "output_tokens" in result:
        result["context_tokens"] = result["prompt_tokens"] + result["output_tokens"]
    return result


class RunCancelled(Exception):
    """Ein direkter Ollama-Run wurde über `cancel_event` abgebrochen."""


def _collect_stream_item(collector, item):
    """Sammelt Antworttext, Thinking, Tool-Calls und Abbruchgrund eines Chunks."""
    message = item.get("message") if isinstance(item.get("message"), dict) else {}
    for key, source in (("text", message.get("content")), ("thinking", message.get("thinking")),
                        ("text", item.get("response"))):
        if isinstance(source, str) and source:
            collector[key] = collector.get(key, "") + source
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        collector.setdefault("tool_calls", []).extend(c for c in calls if isinstance(c, dict))
    if item.get("done"):
        collector["done_reason"] = item.get("done_reason")


class OpenAIStream:
    """Übersetzt einen OpenAI-kompatiblen SSE-Stream (z. B. Strata) in Ollama-Chunks.

    `feed(zeile)` nimmt eine rohe SSE-Zeile und liefert eine Liste von Ollama-förmigen
    Dicts (`message.content`, `message.thinking`, am Ende ein `done`-Objekt mit
    Token- und Dauerfeldern). Zeiten stammen aus dem `timings`-Feld (llama.cpp-Form:
    prompt_n, prompt_ms, predicted_n, predicted_ms), Token aus `usage`.
    """

    def __init__(self, started=None):
        self.started = started if started is not None else time.monotonic()
        self.calls = {}
        self.finish = None
        self.usage = {}
        self.timings = {}
        self.closed = False

    def feed(self, raw):
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        line = line.strip()
        if self.closed or not line.startswith("data:"):
            return []
        data = line[5:].strip()
        if data == "[DONE]":
            return self._final()
        try:
            chunk = json.loads(data)
        except ValueError:
            return []
        if not isinstance(chunk, dict):
            return []
        if isinstance(chunk.get("error"), (dict, str)):
            error = chunk["error"]
            raise ValueError(error.get("message") if isinstance(error, dict) else error)
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        if isinstance(chunk.get("timings"), dict):
            self.timings = chunk["timings"]
        out = []
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            message = {}
            if isinstance(delta.get("content"), str) and delta["content"]:
                message["content"] = delta["content"]
            for key in ("reasoning_content", "reasoning"):
                if isinstance(delta.get(key), str) and delta[key]:
                    message["thinking"] = delta[key]
                    break
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                slot = self.calls.setdefault(call.get("index", len(self.calls)), {"name": "", "arguments": ""})
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                slot["name"] += function.get("name") or ""
                arguments = function.get("arguments")
                slot["arguments"] += arguments if isinstance(arguments, str) else json.dumps(arguments or {})
            if message:
                out.append({"message": dict(message, role="assistant"), "done": False})
            if choice.get("finish_reason"):
                self.finish = choice["finish_reason"]
        return out

    def _final(self):
        self.closed = True
        calls = []
        for _index, slot in sorted(self.calls.items()):
            try:
                arguments = json.loads(slot["arguments"]) if slot["arguments"].strip() else {}
            except ValueError:
                arguments = slot["arguments"]
            calls.append({"function": {"name": slot["name"], "arguments": arguments}})
        message = {"role": "assistant", "content": ""}
        if calls:
            message["tool_calls"] = calls
        def ns(ms):
            return int(ms * 1_000_000) if isinstance(ms, (int, float)) and ms >= 0 else None
        timings, usage = self.timings, self.usage
        prompt = usage.get("prompt_tokens")
        output = usage.get("completion_tokens")
        # `prompt_tokens` ist der volle Prompt (zählt für den Kontext); was davon aus dem Cache
        # kam, steht getrennt und fehlt in `prompt_ms`.
        details = usage.get("prompt_tokens_details")
        cached = valid_number(details.get("cached_tokens")) if isinstance(details, dict) else None
        read = valid_number(timings.get("prompt_n"))
        if cached is None and read is not None and valid_number(prompt) is not None and read < prompt:
            cached = prompt - read
        item = {"done": True, "message": message,
                "done_reason": "length" if self.finish == "length" else "stop",
                "prompt_eval_count": prompt, "prompt_eval_cached_count": cached, "eval_count": output,
                "prompt_eval_duration": ns(timings.get("prompt_ms")),
                "eval_duration": ns(timings.get("predicted_ms")),
                "total_duration": int((time.monotonic() - self.started) * 1_000_000_000)}
        return [{k: v for k, v in item.items() if v is not None}]


LIVE_UPDATE_SECONDS = 1.0


class _TrackedConnection:
    """Merkt sich den Socket einer urllib-Anfrage, damit ein anderer Thread sie beenden kann.

    Beim Laden eines Modells und beim Verarbeiten langer Prompts sendet der Server minutenlang
    nichts. Ein blockierter Lesezugriff endet dann nur, wenn der Socket geschlossen wird.
    """

    def __init__(self):
        self.sock = None
        self.aborted = False
        tracker = self

        def remember(base):
            class Connection(base):
                def connect(self):
                    super().connect()
                    tracker.sock = self.sock
                    if tracker.aborted:
                        tracker.abort()
            return Connection

        class Http(urllib.request.HTTPHandler):
            def http_open(self, request):
                return self.do_open(remember(http.client.HTTPConnection), request)

        class Https(urllib.request.HTTPSHandler):
            def https_open(self, request):
                return self.do_open(remember(http.client.HTTPSConnection), request, context=self._context)

        self._opener = urllib.request.build_opener(Http, Https)

    def open(self, request, timeout):
        return self._opener.open(request, timeout=timeout)

    def abort(self):
        self.aborted = True
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # bereits geschlossen


class _StreamWatch:
    """Begleitet eine laufende Anfrage: Abbruch, Zeitlimit und regelmäßige Lebenszeichen."""

    def __init__(self, connection, cancel_event=None, max_seconds=None, on_tick=None):
        self.connection, self.cancel_event, self.max_seconds = connection, cancel_event, max_seconds
        self.on_tick = on_tick
        self.started = time.monotonic()
        self.reason = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="llmtop-stream-watch", daemon=True)

    def _exceeded(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            return RunCancelled("abgebrochen")
        if self.max_seconds is not None and time.monotonic() - self.started > self.max_seconds:
            return TimeoutError(f"Zeitlimit von {self.max_seconds:g} s überschritten")
        return None

    def _loop(self):
        ticked = self.started
        while not self._stop.wait(0.2):
            self.reason = self.reason or self._exceeded()
            if self.reason is not None:
                self.connection.abort()
                return
            if self.on_tick is not None and time.monotonic() - ticked >= LIVE_UPDATE_SECONDS:
                ticked = time.monotonic()
                try:
                    self.on_tick()
                except Exception as exc:  # die Anzeige darf die Anfrage nie stören
                    log.debug("Live-Stand nicht geschrieben: %s", exc)

    def check(self):
        self.reason = self.reason or self._exceeded()
        if self.reason is not None:
            raise self.reason

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, kind, _exc, _trace):
        self._stop.set()
        self._thread.join(timeout=2.0)
        if self.reason is not None and kind is not None and issubclass(kind, Exception):
            raise self.reason from None  # der Verbindungsfehler ist nur die Folge des Abbruchs
        return False


def cancellable_json(request, timeout, cancel_event=None):
    """Sendet eine Anfrage und liest JSON; `cancel_event` beendet sie auch während des Wartens."""
    connection = _TrackedConnection()
    with _StreamWatch(connection, cancel_event) as watch:
        with connection.open(request, timeout) as response:
            raw = response.read()
        watch.check()
    return json.loads(raw.decode("utf-8"))


def run_ollama_request(host, endpoint, payload, use_nvidia=True, rapl_reader=None, *,
                       echo=True, source="ollama-cli", extra=None, collector=None,
                       cancel_event=None, timeout=600, max_seconds=None,
                       record_history=True, on_chunk=None, api="ollama", api_key=None):
    """Direkter opt-in Ollama-Client mit optionaler Komponentenenergiemessung.

    Die Schlüsselwortparameter erweitern den Client für den Benchmark, ohne das
    Verhalten von `--chat`/`--generate` zu ändern: `echo` steuert die Ausgabe des
    Rohstreams, `extra` ergänzt Run-Felder (z. B. `session_id`), `collector`
    erhält Antworttext, Thinking, Tool-Calls und `done_reason` (nie in der
    History), `cancel_event` und `max_seconds` begrenzen den Lauf (auch während der
    Server noch lädt oder den Prompt verarbeitet).

    Während des Laufs steht jede Sekunde ein Zwischenstand in der Live-Datei. Seine
    Tokenzahl ist aus dem Stream geschätzt (`tokens_estimated`), am Ende zählt der Server.
    """
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError("--chat/--generate benötigt ein Modell im JSON-Payload")
    run = {"schema": 2, "run_id": str(uuid.uuid4()), "source": source,
           "status": "running", "model": model, "started_at": _utc_now(),
           "options": payload.get("options") if isinstance(payload.get("options"), dict) else {}}
    if extra:
        run.update(extra)
    write_live_run(run)
    payload = dict(payload)
    payload["stream"] = True
    request = urllib.request.Request(
        host.rstrip("/") + endpoint, data=json.dumps(payload).encode("utf-8"),
        headers=dict({"Content-Type": "application/json"},
                     **({"Authorization": "Bearer " + api_key} if api_key else {})),
        method="POST")
    final = None
    translator = None
    progress = {"chunks": 0, "chars": 0, "first": None}
    live_lock, finished = threading.Lock(), threading.Event()

    def write_progress():
        first = progress["first"]
        live = dict(run, updated_at=_utc_now())
        if first is not None:
            # Ein Stück enthält meist ein Token, bei Entwurfsdekodierung (Strata) mehrere.
            live.update(output_tokens=max(progress["chunks"], progress["chars"] // 4), tokens_estimated=True,
                        eval_duration_s=max(0.001, time.monotonic() - first))
        with live_lock:
            if not finished.is_set():
                write_live_run(live)

    energy_monitor = EnergyMonitor(use_nvidia=use_nvidia, rapl_reader=rapl_reader).start()
    connection = _TrackedConnection()
    watch = _StreamWatch(connection, cancel_event, max_seconds, write_progress)
    try:
        request_started = watch.started = time.monotonic()
        with watch, connection.open(request, timeout) as response:
            if api == "openai":
                translator = OpenAIStream(request_started)
            for raw in response:
                watch.check()
                if echo:
                    sys.stdout.buffer.write(raw)
                    sys.stdout.buffer.flush()
                if translator is not None:
                    items = translator.feed(raw)
                else:
                    try:
                        items = [json.loads(raw)]
                    except json.JSONDecodeError:
                        continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if collector is not None:
                        _collect_stream_item(collector, item)
                    if on_chunk is not None:
                        on_chunk(item)
                    if not item.get("done"):
                        size = _stream_text_length(item)
                        progress["chunks"] += 1 if size else 0
                        progress["chars"] += size
                    if progress["first"] is None and _stream_has_first_token(item, endpoint):
                        progress["first"] = time.monotonic()
                        run["first_token_duration_s"] = max(0.0, progress["first"] - request_started)
                        write_progress()
                    if item.get("done"):
                        final = item
                        break
                if final is not None:
                    break
            if final is None:
                watch.check()  # Verbindung wegen Abbruch oder Zeitlimit beendet
            if final is None and translator is not None and translator.finish and not translator.closed:
                final = translator._final()[0]  # Strom ohne [DONE], aber mit Abschlussgrund
                if collector is not None:
                    _collect_stream_item(collector, final)
        if final is None:
            raise ValueError("Ollama lieferte kein finales done-Objekt")
        energy = energy_monitor.stop()
        result = final_run(run, final, energy=energy)
        with live_lock:
            finished.set()
        if record_history:
            append_run_history(result)
        write_live_run(result)
        return result
    except BaseException as exc:  # auch Strg-C: Run abschließen und Energiemessung beenden
        with live_lock:
            finished.set()
        energy = energy_monitor.stop()
        result = final_run(run, error=exc, energy=energy)
        if isinstance(exc, (RunCancelled, KeyboardInterrupt)):
            result["status"] = "cancelled"
            result["error"] = "abgebrochen"
        if record_history:
            append_run_history(result)
        write_live_run(result)
        raise


def read_request_payload(value):
    """Liest JSON von einem Argument, einer Datei oder stdin ('-')."""
    if value == "-":
        raw = sys.stdin.read()
    elif value.startswith("@"):
        with open(value[1:], encoding="utf-8") as fh:
            raw = fh.read()
    else:
        raw = value
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Request-Payload muss ein JSON-Objekt sein")
    return payload


def snapshot_record(host, ollama, cpu, ram, gpus, gpu_error, run=None, cpu_power=None):
    """Erzeugt ein datensparsames, JSON-serialisierbares History-Ereignis."""
    cpu_power = cpu_power or {"watt": None, "limit": None, "source": "n/a"}
    return {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": "llmtop",
        "host": host,
        "ollama_version": ollama.get("version"),
        "ollama_ok": bool(ollama.get("ok")),
        "models": ollama.get("models", []),
        "cpu_percent": cpu,
        "cpu_power_watt": cpu_power.get("watt"),
        "cpu_power_limit": cpu_power.get("limit"),
        "cpu_power_source": cpu_power.get("source"),
        "ram": {"percent": ram[0], "total_gib": ram[1], "available_gib": ram[2]},
        "gpus": gpus,
        "errors": ([ollama["error"]] if ollama.get("error") else []) +
                  ([gpu_error] if gpu_error else []),
        "run": run,
    }


def write_history(record, path=None, limit=DEFAULT_HISTORY_LIMIT):
    """Hängt einen Snapshot an; erst beim Doppelten der Grenze wird die Datei gekürzt.

    Der Normalfall schreibt nur eine Zeile. Anhängen und Kürzen laufen unter `run_file_lock`,
    damit TUI und `--once` sich nicht gegenseitig Einträge überschreiben.
    """
    target = os.path.expanduser(path or history_path())
    limit = max(1, int(limit))
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        os.makedirs(os.path.dirname(target) or ".", mode=0o700, exist_ok=True)
        with run_file_lock(target):
            fd = os.open(target, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "r+b") as fh:
                size = fh.seek(0, os.SEEK_END)
                if size:  # eine abgebrochene letzte Zeile nicht mit dem neuen Eintrag verbinden
                    fh.seek(size - 1)
                    if fh.read(1) != b"\n":
                        line = "\n" + line
                fh.write(line.encode("utf-8"))
                fh.flush()
                fh.seek(0)
                count = sum(1 for _line in fh)
            if count > 2 * limit:
                return write_jsonl(list(read_jsonl(target))[-limit:], target)
    except OSError:
        return False
    return True
