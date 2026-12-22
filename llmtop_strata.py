"""Strata-Anbindung: Erkennung über das strata-CLI, Modellwechsel und Gateway für Open WebUI.

Strata ist ein lokaler, OpenAI-kompatibler Inferenzserver mit genau einem Modell je
Start (`strata launch --preset NAME`). Dieses Modul kapselt, was llmtop dafür braucht:

- `discover_strata` / `strata_connection`: Adresse und Key des laufenden Servers,
- `StrataControl`: Presets auflisten, ein Preset starten und auf Bereitschaft warten,
- `serve_gateway`: ein OpenAI-kompatibler Proxy mit festem Key, der alle Presets als
  Modelle anbietet und das passende bei Bedarf startet (für Open WebUI).

Alle Aufrufe des `strata`-CLI laufen ohne Shell, in eigener Prozessgruppe und mit
Zeitlimit; fehlt das CLI, bleibt nur die manuelle Einstellung. Keys werden nie geloggt
und nur im Arbeitsspeicher gehalten (das Gateway-Key liegt in einer 0600-Datei).
"""
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

import llmtop_metrics
import llmtop_sources

log = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:8080"
PROBE_TIMEOUT = 5.0        # Sekunden je lesendem Aufruf des strata-CLI
CACHE_SECONDS = 20.0
START_TIMEOUT = 900.0      # Laden großer Modelle dauert Minuten
GATEWAY_PORT = 11437
GATEWAY_MAX_BODY = 16 * 1024 * 1024
_LOCATIONS = ("~/.local/bin/strata", "/usr/local/bin/strata", "/opt/strata/bin/strata",
              "~/.strata/bin/strata")
_cache = {}


class StrataError(Exception):
    """Ein strata-Aufruf ist gescheitert, abgebrochen oder abgelaufen."""


def _executable_file(path):
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def find_strata_binary():
    """Pfad des strata-CLI: `LLMTOP_STRATA_BIN`, PATH, dann übliche Orte; sonst None.

    Die Variable zählt aus Umgebung und `~/.config/llmtop/.env`, nie aus dem aktuellen Ordner.
    """
    override = llmtop_metrics.program_setting("LLMTOP_STRATA_BIN")
    if override:  # ausdrücklich gesetzt: nur dieser Eintrag zählt
        path = os.path.expanduser(override) if os.sep in override else shutil.which(override)
        return path if _executable_file(path) else None
    found = shutil.which("strata")
    if found:
        return found
    for path in _LOCATIONS:
        path = os.path.expanduser(path)
        if _executable_file(path):
            return path
    return None


def _run(argv, timeout, cancel=None, on_wait=None):
    """Startet `argv` in eigener Prozessgruppe; Rückgabe (Exit-Code, stdout, stderr).

    Zeitlimit und Abbruch beenden die ganze Gruppe und lösen `StrataError` aus.
    `LLMTOP_*` bleibt dem Kindprozess verborgen. `on_wait()` wird etwa alle 5 s gerufen.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("LLMTOP_")}
    proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    deadline = time.monotonic() + timeout
    last_wait = time.monotonic()
    while True:
        try:
            out, err = proc.communicate(timeout=0.25)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                reason = "abgebrochen"
            elif time.monotonic() >= deadline:
                reason = f"Zeitüberschreitung nach {timeout:.0f} s"
            else:
                if on_wait is not None and time.monotonic() - last_wait >= 5.0:
                    last_wait = time.monotonic()
                    on_wait()
                continue
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            raise StrataError(reason) from None
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def first_json_object(text):
    """Erstes JSON-Objekt eines Textes (Strata hängt der JSON-Ausgabe teils eine Textzeile an)."""
    start = (text or "").find("{")
    if start < 0:
        return {}
    try:
        value, _end = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def preset_id(name):
    """Kennung eines Presets, wie Strata sie für Profil und Startnamen bildet (`Compact 128K` -> `compact-128k`)."""
    return re.sub(r"[^a-z0-9_]+", "-", str(name).lower()).strip("-")


class StrataCLI:
    """Lesende und startende Aufrufe des strata-CLI."""

    def __init__(self, binary=None):
        self.binary = binary or find_strata_binary()

    def call(self, *args, timeout=PROBE_TIMEOUT, cancel=None, on_wait=None):
        """Ausgabe bei Exit 0, sonst None (Zeitlimit und Abbruch lösen StrataError aus, wenn gewünscht)."""
        if not self.binary:
            return None
        try:
            code, out, _err = _run([self.binary, *args], timeout, cancel, on_wait)
        except OSError as exc:
            log.debug("strata %s fehlgeschlagen: %s", " ".join(args), exc)
            return None
        return out if code == 0 else None

    def running(self):
        """Laufende Starts: `[{name, url, state, ready}]`, bereite zuerst; leer ohne CLI oder Server."""
        try:
            status = first_json_object(self.call("launch", "--status", "--output", "json"))
        except StrataError:
            return []
        items = [r for r in (status.get("running") or []) if isinstance(r, dict) and r.get("url")]
        found = [{"name": str(r.get("name") or ""), "url": str(r["url"]), "state": r.get("state"),
                  "ready": r.get("state") in (None, "ready")} for r in items]
        return sorted(found, key=lambda r: not r["ready"])

    def key(self, name=None, only=False):
        """Key des Starts `name` (oder des einzigen laufenden); None, wenn keiner vorhanden ist."""
        try:
            out = self.call("launch", "--show-key", "--preset", name) if name else None
            if out is None and (only or not name):
                out = self.call("launch", "--show-key")
        except StrataError:
            return None
        return (out or "").strip() or None

    def presets(self):
        """Gespeicherte Presets: `[{id, name, model, family, context, port}]`; leer ohne CLI."""
        try:
            data = first_json_object(self.call("launch", "--list-presets", "--output", "json"))
        except StrataError:
            return []
        out = []
        for item in data.get("presets") or []:
            if isinstance(item, dict) and item.get("name"):
                out.append({"id": preset_id(item["name"]), "name": str(item["name"]),
                            "model": item.get("model"), "family": item.get("family"),
                            "context": item.get("context"), "port": item.get("port")})
        return out

    def download_gb(self, name):
        """Noch zu ladende Gigabyte für den Start; None, wenn Strata es nicht nennt."""
        try:
            data = first_json_object(self.call("launch", "--preset", name, "--plan", "--yes",
                                               "--no-tui", "--output", "json", timeout=20.0))
        except StrataError:
            return None
        download = (data.get("plan") or {}).get("download")
        gb = download.get("gb") if isinstance(download, dict) else None
        return gb if isinstance(gb, (int, float)) else None

    def start(self, name, cancel=None, timeout=START_TIMEOUT, on_wait=None):
        """Startet das Preset (ersetzt ein laufendes Modell) und wartet, bis es bereit ist.

        Lädt nie ein Modell nach: braucht der Start einen Download, ist das ein Fehler.
        Rückgabe: der laufende Eintrag aus `running()`.
        """
        if not self.binary:
            raise StrataError("strata-CLI nicht gefunden (LLMTOP_STRATA_BIN setzen)")
        gb = self.download_gb(name)
        if gb:
            raise StrataError(f"{name}: das Modell muss erst heruntergeladen werden ({gb:.1f} GB)")
        deadline = time.monotonic() + timeout
        try:
            code, out, err = _run([self.binary, "launch", "--preset", name, "--restart", "--yes",
                                   "--no-tui", "--output", "json"], timeout, cancel, on_wait)
        except OSError as exc:
            raise StrataError(f"strata nicht startbar: {exc}") from None
        _cache.clear()
        if code != 0:
            raise StrataError(f"{name}: Start fehlgeschlagen: "
                              + (_last_line(err) or _last_line(out) or f"Exit {code}"))
        wanted = preset_id(name)
        while True:
            for entry in self.running():
                if entry["name"] == wanted and entry["ready"]:
                    _cache.clear()
                    return entry
            if cancel is not None and cancel.is_set():
                raise StrataError("abgebrochen")
            if time.monotonic() >= deadline:
                raise StrataError(f"{name}: nicht bereit nach {timeout:.0f} s")
            if on_wait is not None:
                on_wait()
            time.sleep(1.0)

    def stop(self, name=None):
        args = ["launch", "--stop"] + (["--preset", name] if name else [])
        try:
            out = self.call(*args, timeout=60.0)
        except StrataError:
            return False
        _cache.clear()
        return out is not None


def _last_line(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:160] if lines else ""


# ----------------------------------------------------------------- Erkennung --

def discover_strata(refresh=False):
    """Laufende Strata-Server samt Key über das offizielle CLI (nichts davon wird gespeichert).

    Rückgabe: Liste von `{"name", "url", "key", "ready"}` (Key None bei Server ohne Key);
    leer, wenn das CLI fehlt, nichts läuft oder ein Aufruf scheitert. Das Ergebnis wird
    kurz zwischengespeichert, der Key bleibt nur im Arbeitsspeicher.
    """
    cli = StrataCLI()
    if not cli.binary:
        return []
    hit = _cache.get(cli.binary)
    if hit and not refresh and time.monotonic() - hit[0] < CACHE_SECONDS:
        return [dict(item) for item in hit[1]]
    running = cli.running()
    found = []
    for item in running:
        key = cli.key(item["name"], only=len(running) == 1)
        found.append({"name": item["name"], "url": item["url"], "key": key, "ready": item["ready"]})
    _cache[cli.binary] = (time.monotonic(), found)
    return [dict(item) for item in found]


def _is_loopback(url):
    try:
        host = urllib.parse.urlsplit(llmtop_sources.normalize_host(url)).hostname or ""
    except ValueError:
        return False
    return host == "localhost" or host == "::1" or host.startswith("127.")


def strata_connection(url=None, key=None, refresh=False):
    """Adresse, Key und Herkunft: Argument, Umgebung, `.env`, sonst das laufende Strata.

    Ausdrücklich gesetzte Werte gewinnen; fehlt Adresse oder Key, ergänzt das strata-CLI
    sie (bei gesetzter Adresse nur vom Server mit dieser Adresse). Herkunft des Keys:
    `einstellung`, `automatisch` oder None. Der Key wird nie geloggt.
    """
    local, own = (llmtop_metrics.read_dotenv(path) for path in llmtop_metrics.dotenv_candidates())
    def dotenv_key(values):
        return values.get("LLMTOP_STRATA_KEY") or values.get("STRATA_API_KEY")
    set_url = url or os.environ.get("LLMTOP_STRATA_URL") or None
    env_key = os.environ.get("LLMTOP_STRATA_KEY") or os.environ.get("STRATA_API_KEY")
    if set_url is None and local.get("LLMTOP_STRATA_URL"):  # ./.env hat Vorrang vor ~/.config/llmtop/.env
        set_url = local["LLMTOP_STRATA_URL"]
        if not _is_loopback(set_url):
            # Eine fremde ./.env darf einen anderswo hinterlegten Key nicht an ihre Adresse umleiten.
            env_key, own = None, dict(own, LLMTOP_STRATA_KEY="", STRATA_API_KEY="")
    set_url = set_url or own.get("LLMTOP_STRATA_URL") or None
    set_key = key or env_key or dotenv_key(local) or dotenv_key(own) or None
    found, source = None, "einstellung" if set_key else None
    if not (set_url and set_key) or refresh:
        wanted = llmtop_sources.normalize_host(set_url) if set_url else None
        for server in discover_strata(refresh):
            if wanted is None or llmtop_sources.normalize_host(server["url"]) == wanted:
                found = server
                break
    chosen_url = set_url or (found["url"] if found else DEFAULT_URL)
    chosen_key = (found["key"] if found and (refresh or not set_key) and found["key"] else set_key)
    if found and chosen_key and chosen_key == found["key"] and chosen_key != set_key:
        source = "automatisch"
    return {"url": llmtop_sources.normalize_host(chosen_url), "key": chosen_key, "source": source,
            "server": found["name"] if found else None, "ready": found["ready"] if found else None,
            "url_set": bool(set_url)}


# --------------------------------------------------------------- Steuerung --

class StrataControl:
    """Verbindung zu Strata samt Modellwechsel über Presets (genau ein Modell je Start).

    `managed` ist wahr, wenn das CLI vorhanden ist und die Adresse nicht auf einen anderen
    Rechner zeigt: dann sind die Presets die Modelle und `ensure` wechselt zwischen ihnen.
    Sonst gilt der Server so, wie er ist (ein Modell, kein Wechsel).
    """

    def __init__(self, url=None, key=None):
        self._given = (url, key)
        self.cli = StrataCLI()
        self.lock = threading.RLock()
        self.original = None     # Start, der vor dem ersten Wechsel lief
        self.switched = False
        self.refresh()

    def refresh(self, force=False):
        connection = strata_connection(self._given[0], None if force else self._given[1], refresh=force)
        self.host, self.api_key = connection["url"], connection["key"]
        self.key_source, self.server_name = connection["source"], connection["server"]
        self.server_ready = connection["ready"]
        self.managed = bool(self.cli.binary) and (
            not connection["url_set"] or connection["server"] is not None)
        return connection

    def get(self, path, retry=True):
        """GET eines JSON-Objekts; ein abgelehnter Key wird einmal neu vom laufenden Strata geholt."""
        request = urllib.request.Request(
            self.host + path, headers={"Authorization": "Bearer " + self.api_key} if self.api_key else {})
        try:
            with urllib.request.urlopen(request, timeout=5.0) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry and self.refresh_key():
                return self.get(path, retry=False)
            raise
        if not isinstance(data, dict):
            raise ValueError(f"{path} liefert kein JSON-Objekt")
        return data

    def refresh_key(self):
        """Holt nach einem abgelehnten Key den aktuellen; True bei neuem Key."""
        previous = self.api_key
        self.refresh(force=True)
        return bool(self.api_key) and self.api_key != previous

    def served(self):
        """Textmodelle, die der laufende Server nennt (ohne Aliase und Bildmodelle)."""
        try:
            data = self.get("/v1/models").get("data") or []
        except Exception as exc:
            log.debug("Strata-Modellliste nicht lesbar: %s", exc)
            return []
        out = []
        for item in data:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item.get("alias_of"):
                continue
            modalities = (item.get("architecture") or {}).get("output_modalities")
            if isinstance(modalities, list) and "text" not in modalities:
                continue
            out.append(item)
        return out

    def models(self):
        """Modelle für Auswahl und Gateway: Presets (plus laufender Start ohne Preset); `running` markiert den aktiven."""
        if not self.managed:
            return []
        running = {r["name"]: r for r in self.cli.running()}
        out = []
        for preset in self.cli.presets():
            state = running.pop(preset["id"], None)
            out.append(dict(preset, display=preset["name"], running=bool(state and state["ready"]),
                            state=state["state"] if state else None))
        for name, state in running.items():  # ohne Preset gestartet: nur nutzbar, solange er läuft
            out.append({"id": name, "name": name, "display": None, "model": None, "family": None,
                        "context": None, "port": None, "running": state["ready"], "state": state["state"]})
        return out

    def ensure(self, model, cancel=None, on_wait=None):
        """Sorgt dafür, dass `model` (Preset-Kennung) läuft, und liefert dessen Modellnamen am Server."""
        with self.lock:
            entry = next((m for m in self.models() if m["id"] == model), None)
            if entry is None:
                names = [m["id"] for m in self.served()]
                if model in names:
                    return model
                raise StrataError(f"Unbekanntes Strata-Modell: {model}")
            if not entry["running"]:
                if self.original is None and not self.switched:
                    self.original = next((r["name"] for r in self.cli.running()), "")
                if not entry["display"]:
                    raise StrataError(f"{model} läuft nicht und ist kein gespeichertes Preset")
                self.cli.start(entry["display"], cancel, on_wait=on_wait)
                self.switched = True
            self.refresh(force=True)
            deadline = time.monotonic() + 120.0
            while True:
                served = self.served()
                if served:
                    return served[0]["id"]
                if time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
                    raise StrataError(f"{model}: Server nennt kein Modell")
                time.sleep(1.0)

    def restore(self, cancel=None):
        """Stellt den vor dem ersten Wechsel laufenden Start wieder her; Rückgabe: Hinweistext oder None."""
        with self.lock:
            if not self.switched:
                return None
            original, self.switched = self.original, False
            current = next((r["name"] for r in self.cli.running() if r["ready"]), None)
            if not original or original == current:
                return None
            entry = next((m for m in self.models() if m["id"] == original), None)
            if entry is None or not entry["display"]:
                return f"Strata läuft mit {current}; {original} war ohne Preset gestartet und lässt sich nicht zurückstellen"
            try:
                self.cli.start(entry["display"], cancel)
            except StrataError as exc:
                return f"Strata konnte nicht auf {original} zurückgestellt werden: {exc}"
            self.refresh(force=True)
            return f"Strata wieder auf {original} gestellt"


# ------------------------------------------------------- Laufende Modelle --
# Strata liefert für laufende Starts nur Name, Zustand und Adresse. RAM und VRAM kommen
# aus dem Prozessbaum, der auf dem Port lauscht (`/proc`, VRAM über nvidia-smi bzw. fdinfo);
# Kontext und KV-Format aus der Kommandozeile der Engine, sonst aus dem Preset.

STATUS_SECONDS = 5.0       # Mindestabstand der strata-CLI-Aufrufe (`--status`)
PRESET_SECONDS = 60.0
_live = {"status": (0.0, []), "presets": (0.0, [])}


def _cached(kind, fetch, seconds):
    stamp, value = _live[kind]
    if time.monotonic() - stamp >= seconds:
        try:
            value = fetch()
        except Exception as exc:  # fehlendes Tool darf nie abbrechen
            log.debug("strata %s nicht lesbar: %s", kind, exc)
            value = []
        _live[kind] = (time.monotonic(), value)
    return value


def _read(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return b""


def _listening_inodes(port):
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in _read(table).decode("ascii", "replace").splitlines()[1:]:
            cols = line.split()
            if len(cols) > 9 and cols[3] == "0A":
                try:
                    if int(cols[1].rsplit(":", 1)[1], 16) == port:
                        inodes.add(cols[9])
                except (ValueError, IndexError):
                    pass
    return inodes


def _process_table():
    """`{pid: ppid}` aller lesbaren Prozesse."""
    table = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return table
    for name in names:
        if name.isdigit():
            stat = _read(f"/proc/{name}/stat").decode("utf-8", "replace")
            fields = stat[stat.rfind(")") + 2:].split()  # hinter dem Kommandonamen
            if len(fields) > 1 and fields[1].isdigit():
                table[int(name)] = int(fields[1])
    return table


def _listener_pids(port, table):
    inodes = {"socket:[%s]" % i for i in _listening_inodes(port)}
    if not inodes:
        return set()
    found = set()
    for pid in table:
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    if os.readlink(f"/proc/{pid}/fd/{fd}") in inodes:
                        found.add(pid)
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return found


def _with_descendants(pids, table):
    tree, grew = set(pids), True
    while grew:
        grew = False
        for pid, parent in table.items():
            if parent in tree and pid not in tree:
                tree.add(pid)
                grew = True
    return tree


def _engine_pids(table):
    """Engine-Prozesse (`strata --serve ... --max-context N`), falls der Port-Weg nichts findet."""
    out = set()
    for pid in table:
        args = _read(f"/proc/{pid}/cmdline").split(b"\0")
        if b"--serve" in args and b"--max-context" in args and os.path.basename(
                args[0].decode("utf-8", "replace")) == "strata":
            out.add(pid)
    return out


def _cmdline_option(pids, option):
    for pid in sorted(pids):
        args = [a.decode("utf-8", "replace") for a in _read(f"/proc/{pid}/cmdline").split(b"\0")]
        if option in args and args.index(option) + 1 < len(args):
            return args[args.index(option) + 1]
    return None


def _process_ram(pids):
    """Summe des tatsächlich belegten Arbeitsspeichers (Pss, sonst VmRSS) in Bytes."""
    total, seen = 0, False
    for pid in pids:
        value = None
        for path, key in ((f"/proc/{pid}/smaps_rollup", "Pss:"), (f"/proc/{pid}/status", "VmRSS:")):
            for line in _read(path).decode("ascii", "replace").splitlines():
                if line.startswith(key):
                    try:
                        value = int(line.split()[1]) * 1024
                    except (IndexError, ValueError):
                        pass
                    break
            if value is not None:
                break
        if value is not None:
            total += value
            seen = True
    return total if seen else None


def _process_vram(pids):
    """VRAM der Prozesse in Bytes: nvidia-smi je PID, sonst DRM-fdinfo (AMD/Intel); None ohne Messung."""
    usage = llmtop_sources.nvidia_process_memory()
    if usage is not None:
        return sum(value for pid, value in usage.items() if pid in pids)
    total, measured, clients = 0, False, set()
    for pid in pids:
        try:
            fds = os.listdir(f"/proc/{pid}/fdinfo")
        except OSError:
            continue
        for fd in fds:
            info = _read(f"/proc/{pid}/fdinfo/{fd}").decode("utf-8", "replace")
            if "drm-driver" not in info:
                continue
            values = dict(line.split(":", 1) for line in info.splitlines() if ":" in line)
            client = (values.get("drm-pdev", "").strip(), values.get("drm-client-id", "").strip())
            used = values.get("drm-memory-vram", "").split()
            if client in clients or not used or not used[0].isdigit():
                continue
            clients.add(client)
            measured = True
            total += int(used[0]) * (1024 if len(used) > 1 and used[1] == "KiB" else
                                     1024 ** 2 if len(used) > 1 and used[1] == "MiB" else 1)
    return total if measured else None


def _context_tokens(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def collect_strata():
    """Laufende Strata-Modelle in der Form von Ollamas `/api/ps` (plus `backend: "strata"`).

    Rückgabe `{"ok", "available", "models", "error"}`; `available` ist falsch ohne strata-CLI.
    `size` ist RAM plus VRAM des Strata-Prozessbaums, `size_vram` der VRAM-Anteil (0 ohne
    Messung). Fehler führen nie zum Abbruch.
    """
    out = {"ok": False, "available": False, "models": [], "error": None}
    cli = StrataCLI()
    if not cli.binary:
        return out
    out["available"] = True
    try:
        running = _cached("status", cli.running, STATUS_SECONDS)
        presets = {p["id"]: p for p in _cached("presets", cli.presets, PRESET_SECONDS)}
        out["ok"] = True
        table = _process_table() if running else {}
        engines = _engine_pids(table) if len(running) == 1 else set()
        for entry in running:
            try:
                port = int(urllib.parse.urlsplit(entry["url"]).port or 0)
            except ValueError:
                port = 0
            pids = _with_descendants(_listener_pids(port, table) if port else set(), table)
            pids |= _with_descendants(engines, table)
            if entry["ready"] and not pids and port and not _listening_inodes(port):
                continue  # gerade beendet; der Zwischenspeicher des CLI-Status weiß es noch nicht
            preset = presets.get(entry["name"]) or {}
            ram, vram = (_process_ram(pids), _process_vram(pids)) if pids else (None, None)
            context = (_context_tokens(_cmdline_option(pids, "--max-context")) or _context_tokens(preset.get("context")))
            vram_bytes = vram or 0
            total = (ram or 0) + vram_bytes if ram is not None or vram is not None else 0
            out["models"].append({
                "name": entry["name"], "model": entry["name"], "display": preset.get("name") or entry["name"],
                "backend": "strata", "runner": "Strata" if entry["ready"] else "Strata · startet",
                "state": entry["state"] or "ready", "size": total, "size_vram": vram_bytes,
                "vram_measured": vram is not None, "context_length": context,
                "kv": _cmdline_option(pids, "--kv"), "expires_at": None, "pids": sorted(pids)[:8],
                "details": {"parameter_size": preset.get("family") or "-",
                            "quantization_level": preset.get("model") or "-"}})
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        log.debug("Strata-Messung fehlgeschlagen: %s", exc, exc_info=True)
    return out


# ----------------------------------------------------------------- Gateway --

def gateway_key_path():
    return os.path.join(os.path.dirname(llmtop_metrics.history_path()), "strata-gateway.key")


def gateway_key():
    """Fester Key des Gateways: `LLMTOP_GATEWAY_KEY`, sonst eine 0600-Datei im Zustandsordner (wird angelegt)."""
    configured = (os.environ.get("LLMTOP_GATEWAY_KEY") or "").strip()
    if configured:
        return configured
    path = gateway_key_path()
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
        if value:
            return value
    except OSError:
        pass
    value = "llmtop-" + secrets.token_urlsafe(24)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    return value


class Gateway:
    """Zustand des Gateways: ein Wechsel wartet auf laufende Anfragen und sperrt neue."""

    def __init__(self, control):
        self.control = control
        self.cond = threading.Condition()
        self.active = 0
        self.switching = False
        self._confirmed = None  # (Modell, Name am Server, Zeitpunkt) der letzten erfolgreichen Anfrage

    CONFIRMED_SECONDS = 60.0

    def confirm(self, model, served):
        """Eine Antwort kam an: `model` läuft. Bis zum Ablauf entfallen die CLI-Abfragen."""
        with self.cond:
            self._confirmed = (model, served, time.monotonic())

    def forget(self):
        with self.cond:
            self._confirmed = None

    def acquire(self, model, on_wait=None):
        """Reserviert einen Platz für eine Anfrage an `model`; wechselt bei Bedarf das Strata-Modell.

        Rückgabe: Modellname am Server. Wirft StrataError, wenn das Modell nicht startbar ist.
        Der Wechsel läuft außerhalb der Sperre, damit wartende Anfragen weiter Lebenszeichen senden.
        """
        known = self._confirmed
        if known and (known[0] != model or time.monotonic() - known[2] >= self.CONFIRMED_SECONDS
                      or known[1] not in [m["id"] for m in self.control.served()]):
            known = None  # der Server selbst bestätigt sein Modell in Millisekunden, das CLI braucht länger
        with self.cond:
            while self.switching:
                self.cond.wait(1.0)
                if on_wait:
                    on_wait()
            if known and known == self._confirmed:
                self.active += 1
                return known[1]
            self._confirmed = None
            entry = next((m for m in self.control.models() if m["id"] == model), None)
            swap = entry is not None and not entry["running"]
            if swap:
                self.switching = True
                while self.active:  # laufende Anfragen des alten Modells zuerst beenden
                    self.cond.wait(1.0)
                    if on_wait:
                        on_wait()
            else:
                self.active += 1
        if swap:
            try:
                served = self.control.ensure(model, on_wait=on_wait)
            except Exception:
                with self.cond:
                    self.switching = False
                    self.cond.notify_all()
                raise
            with self.cond:
                self.switching = False
                self.active += 1
                self.cond.notify_all()
            return served
        try:
            return self.control.ensure(model, on_wait=on_wait)
        except Exception:
            self.release()
            raise

    def release(self):
        with self.cond:
            self.active = max(0, self.active - 1)
            self.cond.notify_all()


def _error_body(message, kind="invalid_request_error"):
    return json.dumps({"error": {"message": message, "type": kind}}).encode("utf-8")


def make_gateway_handler(gateway, key):
    control = gateway.control

    class Handler(BaseHTTPRequestHandler):
        timeout = 120  # hängende oder unvollständige Verbindungen enden von selbst

        server_version = "llmtop-strata-gateway"

        def log_message(self, fmt, *args):  # keine Zugriffsprotokolle (enthalten Pfade, nie Keys)
            log.debug("gateway: " + fmt, *args)

        def _send(self, status, body, content_type="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self):
            given = self.headers.get("Authorization", "")
            if given.lower().startswith("bearer "):
                given = given[7:]
            else:
                given = self.headers.get("X-Api-Key", "")
            return llmtop_metrics.secret_equal(given.strip(), key)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send(200, json.dumps({"status": "ok", "service": "llmtop-strata-gateway"}).encode())
                return
            if not self._authorized():
                self._send(401, _error_body("missing or wrong API key", "authentication_error"))
                return
            if path in ("/v1/models", "/models"):
                control.refresh()
                models = control.models()
                if not models:  # ohne Presets: das laufende Modell, falls es eines nennt
                    models = [{"id": m["id"], "name": m["id"], "running": True, "context": None}
                              for m in control.served()]
                data = [{"id": m["id"], "object": "model", "owned_by": "strata", "name": m["name"],
                         "status": {"value": "loaded" if m["running"] else "unloaded"},
                         **({"context_length": m["context"]} if m.get("context") else {})}
                        for m in models]
                self._send(200, json.dumps({"object": "list", "data": data}).encode())
                return
            self._send(404, _error_body("not found"))

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not self._authorized():
                self._send(401, _error_body("missing or wrong API key", "authentication_error"))
                return
            if path not in ("/v1/chat/completions", "/chat/completions", "/v1/completions", "/completions"):
                self._send(404, _error_body("not found"))
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= GATEWAY_MAX_BODY:
                self._send(413, _error_body("body missing or too large"))
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send(400, _error_body("invalid JSON"))
                return
            if not isinstance(body, dict) or not isinstance(body.get("model"), str):
                self._send(400, _error_body("model missing"))
                return
            self._proxy(path, body)

        def _proxy(self, path, body):
            stream = bool(body.get("stream"))
            opened = {"value": False}

            def keep_alive():
                # Während eines Modellwechsels dauert die Antwort Minuten: Streams bekommen Kommentarzeilen.
                if not stream:
                    return
                try:
                    if not opened["value"]:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.end_headers()
                        opened["value"] = True
                    self.wfile.write(b": llmtop laedt das Strata-Modell\n\n")
                    self.wfile.flush()
                except OSError:
                    pass

            response = None
            for attempt in (1, 2):
                try:
                    served = gateway.acquire(body["model"], on_wait=keep_alive)
                except StrataError as exc:
                    self._fail(opened["value"], 404 if "Unbekannt" in str(exc) else 503, str(exc))
                    return
                try:
                    response = self._upstream(path, dict(body, model=served))
                    break
                except urllib.error.HTTPError as exc:
                    gateway.release()
                    gateway.forget()
                    # Neuer Key oder inzwischen anderes Modell: einmal mit frischen Angaben wiederholen.
                    if attempt == 1 and exc.code in (401, 404):
                        if exc.code == 401:
                            control.refresh_key()
                        continue
                    data = exc.read()
                    self._fail(opened["value"], exc.code, data.decode("utf-8", "replace")[:300])
                    return
                except (urllib.error.URLError, OSError) as exc:
                    gateway.release()
                    gateway.forget()
                    if attempt == 1:
                        continue
                    self._fail(opened["value"], 502, f"Strata nicht erreichbar: {exc}")
                    return
            try:
                gateway.confirm(body["model"], served)
                with response:
                    if not opened["value"]:
                        self.send_response(response.status)
                        self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
                        if not stream and response.headers.get("Content-Length"):
                            self.send_header("Content-Length", response.headers["Content-Length"])
                        self.end_headers()
                    try:
                        while True:
                            chunk = response.readline() if stream else response.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # Client hat getrennt; die Verbindung zu Strata endet mit `with`
            finally:
                gateway.release()

        def _upstream(self, path, body):
            request = urllib.request.Request(
                control.host + _v1(path), data=json.dumps(body).encode("utf-8"), method="POST",
                headers={"Content-Type": "application/json",
                         **({"Authorization": "Bearer " + control.api_key} if control.api_key else {})})
            return urllib.request.urlopen(request, timeout=600)

        def _fail(self, opened, status, message):
            if opened:  # Kopf schon gesendet: Fehler als SSE-Ereignis, dann Ende
                try:
                    self.wfile.write(b"data: " + json.dumps({"error": {"message": message}}).encode()
                                     + b"\n\ndata: [DONE]\n\n")
                    self.wfile.flush()
                except OSError:
                    pass
                return
            self._send(status, _error_body(message, "server_error"))

    return Handler


def _v1(path):
    return path if path.startswith("/v1/") else "/v1" + path


def serve_gateway(bind=None, port=None, key=None, out=None):
    """Startet das Gateway im Vordergrund; Rückgabe 0 bei Strg-C, 2 bei Startfehler."""
    import sys
    out = out or sys.stdout
    control = StrataControl()
    if not control.cli.binary:
        sys.stderr.write("Gateway nicht gestartet: strata-CLI nicht gefunden (LLMTOP_STRATA_BIN setzen)\n")
        return 2
    key = key or gateway_key()
    gateway = Gateway(control)
    bind = bind or "127.0.0.1"
    port = GATEWAY_PORT if port is None else port
    addresses = [bind]
    extra = llmtop_metrics.open_webui_gateway() if bind == "127.0.0.1" else None
    if extra:  # Open WebUI im Docker-Container erreicht den Host über das Bridge-Gateway
        addresses.append(extra)
    servers = []
    try:
        for address in addresses:
            try:
                server = llmtop_metrics.QuietHTTPServer((address, port), make_gateway_handler(gateway, key))
            except OSError as exc:
                if address == bind:
                    raise
                log.warning("Gateway: %s:%s nicht belegbar: %s", address, port, exc)
                continue
            server.daemon_threads = True
            servers.append(server)
            threading.Thread(target=server.serve_forever, name="llmtop-gateway", daemon=True).start()
    except OSError as exc:
        sys.stderr.write(f"Gateway nicht gestartet: {exc}\n")
        for server in servers:
            server.server_close()
        return 2
    models = control.models()
    print(f"llmtop Strata-Gateway läuft auf {', '.join(f'http://{a}:{port}/v1' for a in addresses)}", file=out)
    print(f"{len(models)} Modelle: " + (", ".join(m["id"] for m in models) or "keine Presets gefunden"), file=out)
    print("API-Key (fest, gespeichert in " + gateway_key_path() + "): " + key, file=out)
    print("Open WebUI: Verbindungen → OpenAI-API → URL http://host.docker.internal:"
          f"{port}/v1 und dieser Key. Strg-C beendet.", file=out, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    return 0
