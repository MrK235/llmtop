"""Ollama- und Linux-Sensorquellen fuer llmtop."""
import concurrent.futures
import csv
import glob
import io
import ipaddress
import json
import logging
import math
import os
import re
import socket
import struct
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

GPU_POWER_DISPLAY_SCALE_W = 115.0
# Reine Darstellungsskala, keine gemeldete CPU-Leistungsgrenze.
CPU_POWER_DISPLAY_SCALE_W = 65.0
VENDOR_NAMES = {
    "0x10de": "NVIDIA", "0x1002": "AMD", "0x8086": "Intel",
    "0x15ad": "VMware", "0x1af4": "Virtio",
}
_SYSFS_GPU_LAYOUT = None
_SYSFS_GPU_SIGNATURE = None
_GPU_HWMON_DIR_CACHE = {}
_LAST_OLLAMA_ERROR = None
_LAST_GPU_DEBUG_STATE = None

def http_json(host, path, timeout=2.0):
    with urllib.request.urlopen(host.rstrip("/") + path, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path} liefert kein JSON-Objekt")
    return payload


def normalize_host(value):
    """Normalisiert OLLAMA_HOST und CLI-Werte auf eine API-Basisadresse."""
    host = value.strip()
    if host.startswith(":"):
        host = "localhost" + host
    if not host.startswith(("http://", "https://")):
        host = "http://" + host
    return host.rstrip("/")


OLLAMA_DEFAULT_PORT = 11434


def normalize_ollama_host(value):
    """Ollama-Adresse nach den Regeln von Ollama: ohne Schema gilt Port 11434.

    `0.0.0.0` und `::` sind Lausch-Adressen; angesprochen wird dann der eigene Rechner.
    Mit ausdrücklichem `http://` bleibt der Port wie angegeben (Standard 80).
    """
    text = (value or "").strip().rstrip("/")
    explicit = text.startswith(("http://", "https://"))
    if not explicit and text.count(":") > 1 and not text.startswith("["):
        text = f"[{text}]"  # nackte IPv6-Adresse
    url = normalize_host(text)
    try:
        parsed = urllib.parse.urlsplit(url)
        host, port = parsed.hostname or "", parsed.port
    except ValueError:
        return url
    if port is None and not explicit:
        port = OLLAMA_DEFAULT_PORT
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}" + (f":{port}" if port else "") + parsed.path


def _probe_service(url, kind, timeout=0.45):
    """Prüft eine Ollama- oder Open-WebUI-Adresse ohne Inhalte zu speichern."""
    paths = ("/api/version",) if kind == "ollama" else (
        "/api/config", "/api/v1/configs", "/api/v1/auths/")
    for path in paths:
        request = urllib.request.Request(url.rstrip("/") + path, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status in (200, 204):
                    return True
        except urllib.error.HTTPError as exc:
            # Authentifizierte WebUI-Installationen sind trotz 401/403 erkannt.
            if kind == "open-webui" and exc.code in (401, 403):
                return True
            if exc.code != 404:
                return False
        except (OSError, urllib.error.URLError, ValueError):
            return False
    return False


def _local_ipv4_addresses():
    """Liefert private lokale IPv4-Adressen ohne externe Netzwerkwerkzeuge."""
    addresses = set()
    try:
        for _family, _kind, _proto, _name, address in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET):
            ip = address[0]
            parsed = ipaddress.ip_address(ip)
            if parsed.is_private and not parsed.is_loopback:
                addresses.add(ip)
    except OSError:
        pass
    try:
        import fcntl
        for _index, name in socket.if_nameindex():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                raw = struct.pack("256s", name.encode()[:15])
                address = socket.inet_ntoa(fcntl.ioctl(sock.fileno(), 0x8915, raw)[20:24])
                parsed = ipaddress.ip_address(address)
                if parsed.is_private and not parsed.is_loopback:
                    addresses.add(address)
            except OSError:
                pass
            finally:
                sock.close()
    except (AttributeError, ImportError, OSError):
        pass
    return addresses


def _lan_candidates():
    """Ermittelt eine begrenzte Menge privater LAN-Adressen."""
    hosts = set()
    try:
        with open("/proc/net/arp", encoding="ascii") as fh:
            next(fh, None)
            for line in fh:
                fields = line.split()
                if fields:
                    parsed = ipaddress.ip_address(fields[0])
                    if parsed.is_private and not parsed.is_loopback:
                        hosts.add(fields[0])
    except (OSError, ValueError):
        pass
    # Kein vollständiger Netzscan: maximal das lokale /24 je erkannter Adresse.
    for address in _local_ipv4_addresses():
        try:
            ip = ipaddress.ip_address(address)
            network = ipaddress.ip_network(f"{address}/24", strict=False)
            hosts.update(str(item) for item in network.hosts() if item != ip)
        except ValueError:
            continue
    return sorted(hosts)


def discover_services(docker_candidates=(), include_lan=True):
    """Findet erreichbare Ollama-/Open-WebUI-Instanzen lokal, in Docker und im LAN."""
    candidates = {"ollama": [], "open-webui": []}
    seen = {"ollama": set(), "open-webui": set()}

    def add(kind, url, source):
        try:
            url = normalize_host(url)
        except (AttributeError, ValueError):
            return
        if url in seen[kind]:
            return
        seen[kind].add(url)
        candidates[kind].append({"url": url, "source": source})

    add("ollama", os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434"), "lokal/env")
    add("ollama", "http://127.0.0.1:11434", "lokal")
    add("ollama", "http://localhost:11434", "lokal")
    if os.environ.get("OPEN_WEBUI_URL"):
        add("open-webui", os.environ["OPEN_WEBUI_URL"], "env")
    for port in (3000, 8080):
        add("open-webui", f"http://127.0.0.1:{port}", "lokal")
        add("open-webui", f"http://localhost:{port}", "lokal")
    for kind, urls in docker_candidates:
        for url in urls:
            add(kind, url, "docker")
    def probe(item):
        kind, candidate = item
        return kind, candidate, _probe_service(candidate["url"], kind)

    def probe_all():
        jobs = [(kind, candidate) for kind in candidates for candidate in candidates[kind]
                if not candidate.get("reachable")]
        with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
            for kind, candidate, reachable in pool.map(probe, jobs):
                if reachable:
                    candidate["reachable"] = True

    probe_all()
    if include_lan:
        missing = {kind for kind in candidates
                   if not any(item.get("reachable") for item in candidates[kind])}
        for address in _lan_candidates():
            if "ollama" in missing:
                add("ollama", f"http://{address}:11434", "lan")
            if "open-webui" in missing:
                for port in (3000, 8080):
                    add("open-webui", f"http://{address}:{port}", "lan")
        probe_all()
    result = {}
    for kind, items in candidates.items():
        reachable = [item for item in items if item.get("reachable")]
        loopback = {item["url"] for item in reachable}
        # localhost ist nur ein Alias: erreichbares 127.0.0.1 wird nicht doppelt angeboten.
        result[kind] = [item for item in reachable
                        if "://localhost:" not in item["url"]
                        or item["url"].replace("://localhost:", "://127.0.0.1:", 1) not in loopback]
    return result


# Ollama meldet je nach Version zu kleine Größen (0.40: für ein 17-GiB-Modell 1,7 GiB). Ist die
# Meldung kleiner als dieser Anteil der Modelldatei, zählt die Messung am Prozess.
OLLAMA_PLAUSIBLE_SHARE = 0.7
_OLLAMA_FILE_SIZES = {}   # Digest -> Dateigröße aus /api/tags
_OLLAMA_MODEL_FILES = {}  # Digest -> Pfad der Gewichte aus dem Modelfile
_OLLAMA_MEMORY_CACHE = {"time": None, "pids": {}, "runners": {}}


def nvidia_process_memory():
    """VRAM je Prozess laut nvidia-smi als `{pid: Bytes}`; None ohne Messung."""
    command = _nvidia_command()
    if not command:
        return None
    try:
        result = subprocess.run([command, "--query-compute-apps=pid,used_memory",
                                 "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    usage = {}
    for line in result.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 2 and parts[0].isdigit():
            try:
                usage[int(parts[0])] = usage.get(int(parts[0]), 0) + int(float(parts[1])) * 1024 * 1024
            except ValueError:
                pass
    return usage


def _ollama_runners():
    """Laufende Ollama-Modellprozesse als `{pid: Pfad der Gewichte}`."""
    runners = {}
    for path in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(path, "rb") as handle:
                args = handle.read().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        name = os.path.basename(args[0])
        if name not in ("llama-server", "ollama_llama_server") and not (name == "ollama" and "runner" in args):
            continue
        if "--model" in args[:-1]:
            runners[int(path.split("/")[2])] = args[args.index("--model") + 1]
    return runners


def _ollama_model_file(host, model):
    """Dateiname der Gewichte laut Modelfile (`FROM …/blobs/sha256-…`)."""
    digest = model.get("digest") or model.get("name")
    if digest not in _OLLAMA_MODEL_FILES:
        try:
            request = urllib.request.Request(
                host.rstrip("/") + "/api/show", data=json.dumps({"model": model.get("name")}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=3) as response:
                text = json.loads(response.read().decode("utf-8")).get("modelfile") or ""
        except (OSError, ValueError, AttributeError):
            return None
        match = re.search(r"^FROM\s+(\S+)", text, re.MULTILINE)
        _OLLAMA_MODEL_FILES[digest] = os.path.basename(match.group(1)) if match else None
    return _OLLAMA_MODEL_FILES[digest]


def correct_ollama_memory(host, models):
    """Ersetzt unplausible Größen aus /api/ps durch die Messung am Modellprozess.

    Betroffene Einträge erhalten `size_estimated` (Gesamtgröße aus der Modelldatei, VRAM vom
    Prozess) oder, wenn nichts messbar ist, `vram_measured: False` (Anzeige `n/a`).
    """
    models = [m for m in models if isinstance(m, dict)]
    if any(m.get("digest") and m["digest"] not in _OLLAMA_FILE_SIZES for m in models):
        try:
            for tag in http_json(host, "/api/tags").get("models", []):
                if isinstance(tag, dict) and tag.get("digest") and isinstance(tag.get("size"), (int, float)):
                    _OLLAMA_FILE_SIZES[tag["digest"]] = tag["size"]
        except Exception as exc:
            log.debug("Modellgrößen nicht lesbar: %s", exc)
        for m in models:  # unbekannt gebliebene Modelle nicht bei jeder Abfrage erneut suchen
            _OLLAMA_FILE_SIZES.setdefault(m.get("digest"), None)
    doubtful = [m for m in models if isinstance(m.get("size"), (int, float))
                and m["size"] < OLLAMA_PLAUSIBLE_SHARE * (_OLLAMA_FILE_SIZES.get(m.get("digest")) or 0)]
    if not doubtful:
        return models
    usage, runners = None, {}
    if is_local_host(host):
        cache, now = _OLLAMA_MEMORY_CACHE, time.monotonic()
        if cache["time"] is None or now - cache["time"] > 5.0:
            cache.update(time=now, pids=nvidia_process_memory(), runners=_ollama_runners())
        usage, runners = cache["pids"], cache["runners"]
    for model in doubtful:
        pids = list(runners)
        if len(models) > 1 or len(runners) > 1:
            wanted = _ollama_model_file(host, model)
            pids = [pid for pid, path in runners.items() if wanted and os.path.basename(path) == wanted]
        if usage is None or not pids:
            model["vram_measured"] = False
            continue
        vram = sum(usage.get(pid, 0) for pid in pids)
        model.update(size=max(int(_OLLAMA_FILE_SIZES[model["digest"]]), vram), size_vram=vram,
                     size_estimated=True)
    return models


def collect_ollama(host):
    global _LAST_OLLAMA_ERROR
    st = {"ok": False, "version": None, "models": [], "error": None}
    try:
        st["version"] = http_json(host, "/api/version").get("version")
        st["ok"] = True
        models = http_json(host, "/api/ps").get("models", [])
        if not isinstance(models, list):
            raise ValueError("/api/ps liefert keine Modellliste")
        st["models"] = correct_ollama_memory(host, models)
    except Exception as exc:
        st["error"] = f"{type(exc).__name__}: {exc}"
        now = time.monotonic()
        if (_LAST_OLLAMA_ERROR is None or _LAST_OLLAMA_ERROR[0] != st["error"]
                or now - _LAST_OLLAMA_ERROR[1] >= 60.0):
            log.debug("Ollama-Abfrage fehlgeschlagen: %s", exc, exc_info=True)
        _LAST_OLLAMA_ERROR = (st["error"], now)
    else:
        if _LAST_OLLAMA_ERROR is not None:
            log.debug("Ollama-Abfrage wieder verfügbar")
        _LAST_OLLAMA_ERROR = None
    return st
def _read_text(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except (OSError, UnicodeError):
        return None


def _read_float(path, scale=1.0):
    value = _read_text(path)
    if value is None:
        return None
    try:
        return float(value) * scale
    except ValueError:
        return None


def read_cpu_totals():
    try:
        parts = [int(v) for v in _read_text("/proc/stat").splitlines()[0].split()[1:]]
        if len(parts) < 5:
            raise ValueError("/proc/stat ohne CPU-Werte")
        return sum(parts), parts[3] + parts[4]
    except (AttributeError, IndexError, OSError, ValueError):
        return 0, 0


def cpu_percent(prev, cur):
    if not prev or not cur:
        return None
    dt = cur[0] - prev[0]
    di = cur[1] - prev[1]
    if dt <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (1.0 - di / dt)))


def loadavg():
    try:
        values = _read_text("/proc/loadavg").split()[:3]
        if len(values) == 3:
            return values
    except AttributeError:
        pass
    try:
        return [f"{value:.2f}" for value in os.getloadavg()]
    except OSError:
        return ["-", "-", "-"]


def cpu_count():
    """Liefert die für den Prozess nutzbare logische CPU-Anzahl."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def cpu_name():
    """Liest den vom Kernel gemeldeten CPU-Modellnamen."""
    keys = ("model name", "Model name", "Hardware", "Processor", "cpu model")
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                key, separator, value = line.partition(":")
                if separator and key.strip() in keys and value.strip():
                    name = " ".join(value.split())
                    return re.sub(r"\s+(?:w/|with)\s+Radeon\b.*$", "", name,
                                  flags=re.IGNORECASE).rstrip()
    except OSError:
        pass
    return "unbekannte CPU"


def _to_int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _temperature_value(path):
    value = _read_float(path, 0.001)
    return value if value is not None and -100.0 <= value <= 200.0 else None


def _temperature_score(name, label):
    text = f"{name} {label}".lower()
    if name in ("k10temp", "coretemp", "zenpower", "zenpower3"):
        return 100
    if any(token in text for token in ("package", "tctl", "tdie", "cpu", "core")):
        return 80
    if any(token in text for token in ("x86_pkg", "soc_thermal", "cpu_thermal")):
        return 70
    if name in ("acpitz", "acpi_thermal_rel"):
        return 10
    return 0


def _power_value(path):
    """Liest einen hwmon-/powercap-Wert und verwirft ungültige Werte."""
    value = _read_float(path)
    return value if value is not None and value >= 0 else None


def _power_limit_watt(directory):
    """Liest die erste plausible Leistungsgrenze eines Sensorverzeichnisses."""
    paths = []
    for pattern in ("constraint*_power_limit_uw", "power*_cap", "power*_max",
                    "power*_rated_max", "power_limit_uw"):
        paths.extend(sorted(glob.glob(os.path.join(directory, pattern))))
    for path in paths:
        value = _power_value(path)
        if value is not None and value > 0:
            return value * 1e-6
    return None


def _powercap_zones():
    """Findet powercap-Zonen ohne eine feste Intel-Verzeichnisstruktur."""
    zones = []
    seen = set()
    for root in ("/sys/class/powercap", "/sys/devices/virtual/powercap"):
        if not os.path.isdir(root):
            continue
        for directory, subdirs, files in os.walk(root):
            if "energy_uj" not in files and "power_uw" not in files:
                continue
            real = os.path.realpath(directory)
            if real in seen:
                continue
            seen.add(real)
            name = _read_text(os.path.join(directory, "name")) or os.path.basename(directory)
            zones.append((directory, name))
    def priority(item):
        name = item[1].lower()
        if name == "package-0":
            return (0, name)
        if re.search(r"(?:package|socket)(?:[-_]?[0-9]+)?$", name):
            return (1, name)
        if "package" in name or "socket" in name:
            return (2, name)
        return (3, name)
    return sorted(zones, key=priority)


_CPU_POWER_SAMPLES = {}


def _counter_power(energy, timestamp, prior, maximum):
    """Berechnet Watt aus zwei monotonen Energiezählerständen."""
    if prior is None:
        return None
    old_energy, old_timestamp = prior
    elapsed = timestamp - old_timestamp
    if elapsed <= 0 or energy < 0 or old_energy < 0:
        return None
    delta = energy - old_energy
    if delta < 0:
        if maximum is None or maximum <= 0 or old_energy > maximum or energy > maximum:
            return None
        delta = (maximum - old_energy) + energy
    if delta < 0:
        return None
    watt = delta / elapsed / 1_000_000.0
    return watt if math.isfinite(watt) and watt <= 10000.0 else None


class PrivilegedRaplReader:
    """Liest RAPL-Zähler über einen ausdrücklich gestarteten Root-Helper."""

    def __init__(self, process):
        self.process = process
        self._lock = threading.Lock()
        self._latest = None
        self._sequence = 0
        self._last_sequence = 0
        self._prior = None
        self._thread = threading.Thread(target=self._read_output,
                                        name="llmtop-rapl-helper", daemon=True)

    @classmethod
    def start(cls, script_path):
        script_path = os.path.abspath(script_path)
        command = [sys.executable, script_path, "--rapl-helper"]
        if os.geteuid() != 0:
            sudo = shutil.which("sudo")
            if not sudo:
                raise OSError("sudo nicht gefunden")
            command.insert(0, sudo)
            command.insert(1, "-n")
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, close_fds=True)
        time.sleep(0.05)
        if process.poll() is not None:
            raise OSError("privilegierter RAPL-Helper konnte nicht gestartet werden")
        reader = cls(process)
        reader._thread.start()
        return reader

    def _read_output(self):
        try:
            for line in self.process.stdout:
                try:
                    item = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(item, dict):
                    continue
                energy = item.get("energy_uj")
                timestamp = item.get("timestamp")
                try:
                    energy = float(energy)
                    timestamp = float(timestamp)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(energy) or not math.isfinite(timestamp) or energy < 0:
                    continue
                maximum = item.get("max_energy_range_uj")
                limit = item.get("limit_watt")
                try:
                    maximum = float(maximum) if maximum is not None else None
                    limit = float(limit) if limit is not None else None
                except (TypeError, ValueError):
                    continue
                if (maximum is not None and (not math.isfinite(maximum) or maximum <= 0) or
                        limit is not None and (not math.isfinite(limit) or limit <= 0)):
                    continue
                name = str(item.get("name") or "package-0")[:80]
                with self._lock:
                    self._sequence += 1
                    self._latest = (self._sequence, energy, timestamp, maximum, limit, name)
        except (OSError, ValueError, TypeError):
            pass

    def energy_snapshot(self):
        """Liefert den zuletzt gelesenen kumulativen RAPL-Zähler in Joule."""
        with self._lock:
            item = self._latest
        if item is None:
            return None
        _sequence, energy, _timestamp, _maximum, _limit, name = item
        return {"scope": f"cpu-package:{name}", "energy_j": energy / 1_000_000.0,
                "range_j": _maximum / 1_000_000.0 if _maximum else None}

    def sample(self):
        with self._lock:
            item = self._latest
        if item is None:
            return None
        sequence, energy, timestamp, maximum, limit, name = item
        source = f"RAPL (sudo) {name}"
        if sequence == self._last_sequence:
            return {"watt": None, "limit": limit, "source": source}
        self._last_sequence = sequence
        watt = _counter_power(energy, timestamp, self._prior, maximum)
        self._prior = (energy, timestamp)
        return {"watt": watt, "limit": limit, "source": source}

    def stop(self):
        process = self.process
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=0.5)
        try:
            process.stdout.close()
        except (AttributeError, OSError):
            pass


def run_rapl_helper(interval=0.5):
    """Gibt privilegierte RAPL-Messpunkte als JSONL aus."""
    try:
        while True:
            zones = _powercap_zones()
            record = None
            for directory, name in zones:
                energy = _power_value(os.path.join(directory, "energy_uj"))
                if energy is None:
                    continue
                maximum = _power_value(os.path.join(directory, "max_energy_range_uj"))
                record = {"timestamp": time.monotonic(), "name": name,
                          "energy_uj": energy, "max_energy_range_uj": maximum,
                          "limit_watt": _power_limit_watt(directory)}
                break
            if record is not None:
                sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
                sys.stdout.flush()
            time.sleep(max(0.2, float(interval)))
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    return 0


def _rapl_cpu_power():
    """Liest CPU-Package-Leistung direkt aus powercap/RAPL."""
    zones = _powercap_zones()
    for directory, name in zones:
        direct = _power_value(os.path.join(directory, "power_uw"))
        limit = _power_limit_watt(directory)
        source = f"RAPL {name}"
        if direct is not None:
            return {"watt": direct * 1e-6, "limit": limit, "source": source}
        energy = _power_value(os.path.join(directory, "energy_uj"))
        if energy is None:
            continue
        now = time.monotonic()
        key = os.path.realpath(directory)
        prior = _CPU_POWER_SAMPLES.get(key)
        _CPU_POWER_SAMPLES[key] = (energy, now)
        if prior is None:
            return {"watt": None, "limit": limit, "source": source}
        maximum = _power_value(os.path.join(directory, "max_energy_range_uj"))
        watt = _counter_power(energy, now, prior, maximum)
        return {"watt": watt, "limit": limit, "source": source}
    return None


def _hwmon_cpu_power():
    """Liest CPU-nahe hwmon-Leistung, ohne GPU-hwmon zu übernehmen."""
    gpu_words = ("amdgpu", "nvidia", "nouveau", "radeon", "gpu", "drm", "i915", "xe")
    cpu_names = ("coretemp", "k10temp", "zenpower", "zenpower3", "cpu", "package", "soc")
    candidates = []
    for hwmon in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        real = os.path.realpath(hwmon).lower()
        name = (_read_text(os.path.join(hwmon, "name")) or "").lower()
        labels = []
        for label_path in sorted(glob.glob(os.path.join(hwmon, "power*_label"))):
            label = _read_text(label_path)
            if label:
                labels.append(label.lower())
        text = " ".join((real, name, *labels))
        if any(word in text for word in gpu_words):
            continue
        explicit_cpu = (name in cpu_names or any(word in text for word in
                        ("cpu", "package", "socket", "core", "soc")))
        if not explicit_cpu:
            continue
        for pattern in ("power*_input", "power*_average"):
            for path in sorted(glob.glob(os.path.join(hwmon, pattern))):
                value = _power_value(path)
                if value is None:
                    continue
                number = re.search(r"power(\d+)_", os.path.basename(path))
                label = (_read_text(path.replace("_input", "_label").replace("_average", "_label"))
                         or (f"power{number.group(1)}" if number else "power"))
                score = 2 if name in cpu_names else 1
                candidates.append((score, value * 1e-6, _power_limit_watt(hwmon),
                                   f"hwmon {name or 'cpu'}/{label}"))
    if candidates:
        _score, watt, limit, source = max(candidates, key=lambda item: item[0])
        return {"watt": watt, "limit": limit, "source": source}
    return None


def _tcc_json_output(output):
    """Extrahiert das JSON-String-Ergebnis von busctl oder dbus-send."""
    try:
        values = shlex.split(output.strip())
    except ValueError:
        values = []
    candidates = values + [output.strip()]
    for value in candidates:
        if value.startswith("{"):
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def _tcc_cpu_power():
    """Optionaler, rein lesender TUXEDO-Control-Center-Fallback."""
    service = "com.tuxedocomputers.tccd"
    path = "/com/tuxedocomputers/tccd"
    interface = service
    busctl = shutil.which("busctl")
    dbus_send = shutil.which("dbus-send")
    if not busctl and not dbus_send:
        return None
    try:
        if busctl:
            status = subprocess.run([busctl, "--system", "--no-pager", "status", service],
                                    capture_output=True, text=True, timeout=1.0)
            if status.returncode != 0:
                return None
            command = [busctl, "--system", "--no-pager", "call", service, path,
                       interface, "GetCpuPowerValuesJSON"]
        else:
            command = [dbus_send, "--system", "--print-reply", "--dest=" + service,
                       path, interface + ".GetCpuPowerValuesJSON"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    values = _tcc_json_output(result.stdout)
    if not values:
        return None
    watt = values.get("powerDraw")
    limit = values.get("maxPowerLimit")
    try:
        watt = float(watt)
        limit = float(limit) if limit is not None else None
    except (TypeError, ValueError):
        return None
    if (not math.isfinite(watt) or watt < 0 or watt > 10000 or
            (limit is not None and (not math.isfinite(limit) or limit <= 0 or limit > 10000))):
        return None
    return {"watt": watt, "limit": limit, "source": "TCC D-Bus"}


def _gpu_cpu_power(gpus):
    """Nutzt die Leistung der AMD-APU (Grafik im Prozessor) für die CPU-Anzeige."""
    if not isinstance(gpus, (list, tuple)):
        return None
    for index, gpu in enumerate(gpus):
        if gpu.get("power_scope") != "cpu":
            continue
        watt = gpu.get("power_watt")
        if not isinstance(watt, (int, float)) or not math.isfinite(watt) or watt < 0:
            return None
        return {"watt": watt, "limit": gpu.get("power_limit"),
                "source": f"GPU{index} sysfs (CPU/APU)"}
    return None


def collect_cpu_power(privileged_reader=None, gpus=None):
    """Liefert CPU-Package-Power über die definierte Fallback-Kette.

    RAPL bleibt bewusst die letzte direkte Quelle, da die AMD-APU-Leistung
    lokal bereits über den sysfs-Wert der APU verfügbar ist.
    """
    result = _gpu_cpu_power(gpus)
    if result is not None:
        return result
    for reader, fallback_source in ((_hwmon_cpu_power, "CPU-hwmon"),
                                    (_tcc_cpu_power, "TCC D-Bus")):
        result = reader()
        if result is not None:
            return {"watt": result.get("watt"), "limit": result.get("limit"),
                    "source": result.get("source") or fallback_source}
    if privileged_reader is not None:
        result = privileged_reader.sample()
        if result is not None:
            return {"watt": result.get("watt"), "limit": result.get("limit"),
                    "source": result.get("source") or "RAPL (sudo)"}
    result = _rapl_cpu_power()
    if result is not None:
        return {"watt": result.get("watt"), "limit": result.get("limit"),
                "source": result.get("source") or "RAPL"}
    return {"watt": None, "limit": None, "source": "keine CPU-Powerquelle"}


def cpu_temperature():
    """Liest CPU-Temperatur über hwmon und generische Thermal-Zones."""
    candidates = []
    for hwmon in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = (_read_text(os.path.join(hwmon, "name")) or "").lower()
        for path in sorted(glob.glob(os.path.join(hwmon, "temp*_input"))):
            value = _temperature_value(path)
            if value is None:
                continue
            label = _read_text(path.replace("_input", "_label"))
            label = label or os.path.basename(path).replace("_input", "")
            score = _temperature_score(name, label)
            if score:
                candidates.append((score, value, f"{name or 'hwmon'}/{label}"))
    if candidates:
        _score, value, source = max(candidates, key=lambda item: item[0])
        return value, source

    zones = []
    for zone in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        zone_type = (_read_text(os.path.join(zone, "type")) or "").lower()
        value = _temperature_value(os.path.join(zone, "temp"))
        if value is None:
            continue
        score = _temperature_score(zone_type, "")
        if score:
            zones.append((score, value, f"thermal/{zone_type}"))
    if zones:
        _score, value, source = max(zones, key=lambda item: item[0])
        return value, source
    return None, "keine CPU-Temperaturquelle"


def _mountinfo_unescape(value):
    return re.sub(r"\\([0-7]{3})",
                  lambda match: chr(int(match.group(1), 8)), value)


def _cgroup_mounts():
    """Ermittelt cgroup-Mounts und den relativen Pfad des aktuellen Prozesses."""
    relative = {}
    for line in (_read_text("/proc/self/cgroup") or "").splitlines():
        fields = line.split(":", 2)
        if len(fields) == 3:
            controllers, path = fields[1], fields[2].lstrip("/")
            relative["v2" if not controllers else "memory"] = path
    mounts = []
    mountinfo = _read_text("/proc/self/mountinfo") or ""
    for line in mountinfo.splitlines():
        fields = line.split(" - ", 1)
        if len(fields) != 2:
            continue
        left, right = fields
        left_fields = left.split()
        right_fields = right.split()
        if len(left_fields) < 6 or len(right_fields) < 3:
            continue
        mount_point = _mountinfo_unescape(left_fields[4])
        filesystem = right_fields[0]
        options = set(left_fields[5].split(",")) | set(right_fields[2].split(","))
        kind = "v2" if filesystem == "cgroup2" else "memory" if (
            filesystem == "cgroup" and "memory" in options) else None
        if kind is not None:
            mounts.append(os.path.join(mount_point, relative.get(kind, "")))
    mounts.extend(("/sys/fs/cgroup", "/sys/fs/cgroup/memory"))
    return list(dict.fromkeys(mounts))


def _cgroup_memory(total_kb):
    """Liest eine endliche Speichergrenze des aktuellen cgroups."""
    host_bytes = total_kb * 1024
    for path in _cgroup_mounts():
        current = _read_float(os.path.join(path, "memory.current"))
        limit = _read_float(os.path.join(path, "memory.max"))
        if current is None or limit is None:
            current = _read_float(os.path.join(path, "memory.usage_in_bytes"))
            limit = _read_float(os.path.join(path, "memory.limit_in_bytes"))
        if current is None or limit is None or limit <= 0 or limit >= host_bytes * 1.5:
            continue
        current = max(0.0, min(current, limit))
        return limit / 1024.0, max(0.0, limit - current) / 1024.0
    return None


def get_ram_pct():
    """RAM % aus meminfo, bei endlichem cgroup-Limit aus dem cgroup."""
    mem = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts:
                    mem[key] = int(parts[0])
    except (OSError, ValueError, IndexError):
        return None, None, None
    mem_total_kb = mem.get("MemTotal")
    if not mem_total_kb:
        return None, None, None
    cgroup = _cgroup_memory(mem_total_kb)
    if cgroup:
        total_kb, available_kb = cgroup
    else:
        available_kb = mem.get("MemAvailable")
        if available_kb is None:
            available_kb = (mem.get("MemFree", 0) + mem.get("Buffers", 0) +
                            mem.get("Cached", 0) + mem.get("SReclaimable", 0) -
                            mem.get("Shmem", 0))
        available_kb = max(0.0, min(float(mem_total_kb), available_kb))
        total_kb = float(mem_total_kb)
    ram_pct = 100.0 * (total_kb - available_kb) / total_kb if total_kb else None
    return ram_pct, total_kb / 1024.0 / 1024.0, available_kb / 1024.0 / 1024.0


def _number(text):
    if text is None or text.strip() in ("", "N/A", "[N/A]"):
        return None
    try:
        return float(text.strip())
    except ValueError:
        return None


def _normalize_pci_id(value):
    value = (value or "").strip().lower()
    match = re.match(r"^(?:0x)?([0-9a-f]{4,8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])$", value)
    if not match:
        return value or None
    domain = int(match.group(1), 16)
    return f"{domain:04x}:{match.group(2)}:{match.group(3)}.{match.group(4)}"


def _pci_short_id(value):
    value = (value or "").strip().lower()
    if value.startswith("0x"):
        value = value[2:]
    return value.zfill(4) if re.fullmatch(r"[0-9a-f]{1,4}", value) else None


def _pci_device_name(device):
    vendor_id = _pci_short_id(_read_text(os.path.join(device, "vendor")))
    device_id = _pci_short_id(_read_text(os.path.join(device, "device")))
    if not vendor_id or not device_id:
        return None
    for database in ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids",
                     "/usr/share/pci.ids"):
        try:
            with open(database, encoding="utf-8", errors="replace") as fh:
                vendor_match = False
                for line in fh:
                    if line.startswith(vendor_id + " "):
                        vendor_match = True
                    elif not line.startswith("\t") and line.strip() and not line.startswith("#"):
                        vendor_match = False
                    elif vendor_match and line.startswith("\t" + device_id + " "):
                        return line.split(None, 1)[1].strip()
        except OSError:
            continue
    return None


def _nvidia_command():
    command = shutil.which("nvidia-smi")
    if command:
        return command
    for path in ("/usr/bin/nvidia-smi", "/usr/local/bin/nvidia-smi",
                 "/opt/nvidia/bin/nvidia-smi", "/usr/lib/wsl/lib/nvidia-smi",
                 "/run/opengl-driver/bin/nvidia-smi",
                 "/run/current-system/sw/bin/nvidia-smi"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


# Jeder nvidia-smi-Aufruf weckt eine schlafende Grafikkarte und hält eine untätige wach (auf
# Notebooks mehrere Watt). Der Energiezustand steht in sysfs und lässt sich ohne Wecken lesen.
NVIDIA_IDLE_POLLS = 3           # so viele untätige Messungen, dann Pause, damit die Karte einschlafen kann
NVIDIA_IDLE_PAUSE = 20.0        # Länge dieser Pause in Sekunden
NVIDIA_AWAKE_HOLD = 300.0       # schläft die Karte in der Pause nicht ein, so lange normal weitermessen
NVIDIA_IDLE_MEMORY_MB = 64
_NVIDIA_STATE = {"gpus": [], "idle": 0, "last": None, "hold": 0.0}
_NVIDIA_STATE_LOCK = threading.Lock()


def _nvidia_power_states(root="/sys/bus/pci/devices"):
    """Laufzeitzustand der NVIDIA-Grafikkarten: `{pci_id: "active"|"suspended"}`.

    Leer ohne passende Geräte (z. B. WSL); Karten ohne automatisches Einschlafen
    (`power/control` ungleich `auto`) gelten als `active`.
    """
    states = {}
    for device in glob.glob(os.path.join(root, "*")):
        if (_read_text(os.path.join(device, "vendor")) or "").lower() != "0x10de":
            continue
        if not (_read_text(os.path.join(device, "class")) or "").startswith("0x03"):
            continue
        automatic = _read_text(os.path.join(device, "power", "control")) == "auto"
        status = _read_text(os.path.join(device, "power", "runtime_status"))
        states[_normalize_pci_id(os.path.basename(device))] = (
            "suspended" if automatic and status == "suspended" else "active" if automatic else "on")
    return states


def _nvidia_model(pci_id):
    """Modellname aus `/proc/driver/nvidia` (weckt die Karte nicht)."""
    for line in (_read_text(f"/proc/driver/nvidia/gpus/{pci_id}/information") or "").splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "Model" and value.strip():
            return value.strip()
    return None


def _sleeping_gpu(pci_id, known):
    """Eintrag einer schlafenden Karte: Name und VRAM-Größe bekannt, keine Messwerte."""
    previous = next((g for g in known if g.get("pci_id") == pci_id), {})
    return {"name": previous.get("name") or _nvidia_model(pci_id) or "NVIDIA GPU", "util": None,
            "mem_total": previous.get("mem_total"), "mem_used": None, "vram_pct": None,
            "power_watt": None, "power_limit": previous.get("power_limit"), "temp_c": None,
            "temp_source": None, "source": "nvidia-smi", "pci_id": pci_id, "vendor": "NVIDIA",
            "asleep": True}


def nvidia_gpus(wake=False):
    """NVIDIA-Karten über nvidia-smi; schlafende Karten bleiben ohne `wake` ungestört.

    Ist die Karte untätig, pausiert die Abfrage kurz, damit sie überhaupt einschlafen kann;
    bis dahin gilt die letzte Messung. `wake=True` misst immer (Benchmark, VRAM-Größe).
    """
    if not _nvidia_command():
        return []
    states = _nvidia_power_states()
    now = time.monotonic()
    with _NVIDIA_STATE_LOCK:
        state = _NVIDIA_STATE
        if not wake and states and all(value == "suspended" for value in states.values()):
            state.update(idle=0, last=None, hold=0.0)
            return [_sleeping_gpu(pci_id, state["gpus"]) for pci_id in sorted(states)]
        can_sleep = bool(states) and all(value != "on" for value in states.values())
        if (not wake and can_sleep and state["idle"] >= NVIDIA_IDLE_POLLS and state["last"] is not None
                and now >= state["hold"]):
            if now - state["last"] < NVIDIA_IDLE_PAUSE:
                return [dict(g) for g in state["gpus"]]
            state.update(idle=0, hold=now + NVIDIA_AWAKE_HOLD)  # blieb wach: etwas anderes nutzt sie
    gpus = _query_nvidia()
    with _NVIDIA_STATE_LOCK:
        if gpus:
            idle = all(not g["util"] and (g["mem_used"] or 0) < NVIDIA_IDLE_MEMORY_MB for g in gpus)
            _NVIDIA_STATE.update(gpus=[dict(g) for g in gpus], last=now,
                                 idle=_NVIDIA_STATE["idle"] + 1 if idle else 0)
    return gpus


def _query_nvidia():
    command = _nvidia_command()
    if not command:
        return []
    queries = (
        "index,name,pci.bus_id,utilization.gpu,memory.total,memory.used,power.draw,power.limit,enforced.power.limit,temperature.gpu",
        "name,utilization.gpu,memory.total,memory.used,power.draw,power.limit,enforced.power.limit,temperature.gpu",
    )
    result = None
    fields = None
    for query in queries:
        cmd = [command, f"--query-gpu={query}", "--format=csv,noheader,nounits"]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=4)
        except (OSError, subprocess.TimeoutExpired):
            return []
        if result.returncode == 0:
            fields = query.split(",")
            break
    if result is None or result.returncode != 0:
        return []

    gpus = []
    for row in csv.reader(io.StringIO(result.stdout)):
        values = [item.strip() for item in row]
        if len(values) != len(fields):
            continue
        item = dict(zip(fields, values))
        mem_total, mem_used = _to_int(item.get("memory.total")), _to_int(item.get("memory.used"))
        vram_pct = (max(0.0, min(100.0, 100.0 * mem_used / mem_total))
                    if mem_total and mem_used is not None else None)
        power_limit = _number(item.get("power.limit")) or _number(item.get("enforced.power.limit"))
        util = _to_int(item.get("utilization.gpu"))
        gpus.append({
            "name": item.get("name", "NVIDIA GPU"),
            "util": max(0, min(100, util)) if util is not None else None,
            "mem_total": mem_total, "mem_used": mem_used, "vram_pct": vram_pct,
            "power_watt": _number(item.get("power.draw")), "power_limit": power_limit,
            "temp_c": _number(item.get("temperature.gpu")),
            "temp_source": "nvidia-smi", "source": "nvidia-smi",
            "pci_id": _normalize_pci_id(item.get("pci.bus_id")), "vendor": "NVIDIA",
        })
    return gpus


def _gpu_util(device):
    direct = (os.path.join(device, "gpu_busy_percent"),
              os.path.join(device, "gt_busy_percent"),
              os.path.join(device, "busy_percent"))
    for path in direct:
        value = _to_int(_read_text(path))
        if value is not None:
            return max(0, min(100, value))
    paths = []
    for relative in ("gt/gt*/gt_busy_percent", "gt/gt*/busy_percent",
                     "gt*/gt_busy_percent", "gt*/busy_percent"):
        paths.extend(glob.glob(os.path.join(device, relative)))
    values = [_to_int(_read_text(path)) for path in sorted(set(paths))]
    values = [value for value in values if value is not None]
    if values:
        return max(0, min(100, round(sum(values) / len(values))))
    return None


_RC6_STATE = {}


def _intel_rc6_util(card):
    """Näherung der Intel-iGPU-Auslastung aus der RC6-Ruhezeit (None ohne Zähler).

    i915/xe bieten oft kein `gt_busy_percent`; `rc6_residency_ms` zählt die Zeit im
    Ruhezustand. Auslastung = 100 % minus Ruhezeitanteil seit der letzten Messung,
    die erste Messung liefert daher None.
    """
    if not card:
        return None
    paths = [os.path.join(card, "power", "rc6_residency_ms")]
    paths += sorted(glob.glob(os.path.join(card, "gt", "gt*", "rc6_residency_ms")))
    values = [_to_int(_read_text(path)) for path in paths if os.path.exists(path)]
    values = [value for value in values if value is not None]
    if not values:
        return None
    # card/power und gt/gt0 zeigen oft denselben Zähler; bei mehreren GTs gilt der Mittelwert.
    rc6, now = sum(values) / len(values), time.monotonic()
    previous = _RC6_STATE.get(card)
    _RC6_STATE[card] = (now, rc6)
    if previous is None or now <= previous[0]:
        return None
    elapsed_ms = (now - previous[0]) * 1000.0
    idle = max(0.0, min(1.0, (rc6 - previous[1]) / elapsed_ms))
    return round(100.0 * (1.0 - idle))


def _gpu_hwmon_dirs(device):
    device_real = os.path.realpath(device)
    cached = _GPU_HWMON_DIR_CACHE.get(device_real)
    if cached is not None and all(os.path.exists(path) for path in cached):
        return list(cached)
    if cached is not None:
        _GPU_HWMON_DIR_CACHE.pop(device_real, None)
    candidates = glob.glob("/sys/class/hwmon/hwmon*")
    candidates += glob.glob(os.path.join(device, "hwmon", "hwmon*"))
    result = []
    for path in candidates:
        real = os.path.realpath(path)
        if real == device_real or real.startswith(device_real + os.sep):
            if path not in result:
                result.append(path)
    result = sorted(result)
    _GPU_HWMON_DIR_CACHE[device_real] = tuple(result)
    return result


def _gpu_hwmon_values(device):
    temp_c = temp_source = power_watt = power_limit = None
    for hwmon in _gpu_hwmon_dirs(device):
        name = _read_text(os.path.join(hwmon, "name")) or "hwmon"
        if temp_c is None:
            for path in sorted(glob.glob(os.path.join(hwmon, "temp*_input"))):
                value = _temperature_value(path)
                if value is None:
                    continue
                label = _read_text(path.replace("_input", "_label"))
                label = label or os.path.basename(path).replace("_input", "")
                temp_c, temp_source = value, f"sysfs/{name}/{label}"
                break
        power_paths = sorted(glob.glob(os.path.join(hwmon, "power*_input")))
        power_paths += sorted(glob.glob(os.path.join(hwmon, "power*_average")))
        for path in power_paths:
            value = _read_float(path, 1e-6)
            if value is None:
                continue
            power_watt = value
            number = re.search(r"power(\d+)_", os.path.basename(path))
            if number:
                prefix = os.path.join(hwmon, f"power{number.group(1)}")
                for suffix in ("_cap", "_max", "_rated_max"):
                    power_limit = _read_float(prefix + suffix, 1e-6)
                    if power_limit is not None:
                        break
            break
        if temp_c is not None and power_watt is not None:
            break
    return temp_c, temp_source, power_watt, power_limit


def _read_vram(device):
    used = _to_int(_read_text(os.path.join(device, "mem_info_vram_used")))
    total = _to_int(_read_text(os.path.join(device, "mem_info_vram_total")))
    if total is not None and total <= 0:
        total = None
    if used is not None:
        used /= 1024 * 1024
    if total is not None:
        total /= 1024 * 1024
    pct = (max(0.0, min(100.0, 100.0 * used / total))
           if total and used is not None else None)
    return used, total, pct


def _has_apu_sensor(device):
    """AMD-APU: nur Grafik im Prozessor meldet amdgpu-seitig die Spannung `vddnb` (Northbridge)."""
    return any(_read_text(path) == "vddnb" for hwmon in _gpu_hwmon_dirs(device)
               for path in glob.glob(os.path.join(hwmon, "in*_label")))


def _sysfs_gpu_layout():
    """Ermittelt stabile GPU-Metadaten und hält sie zwischen Samples vor."""
    global _SYSFS_GPU_LAYOUT, _SYSFS_GPU_SIGNATURE
    cards = [path for path in glob.glob("/sys/class/drm/card[0-9]*")
             if re.search(r"card(\d+)$", path)]
    cards.sort(key=lambda path: int(re.search(r"card(\d+)$", path).group(1)))
    devices = [(card, os.path.join(card, "device")) for card in cards
               if os.path.exists(os.path.join(card, "device"))]
    signature = tuple((card, os.path.realpath(device)) for card, device in devices)
    if _SYSFS_GPU_LAYOUT is not None and signature == _SYSFS_GPU_SIGNATURE:
        return _SYSFS_GPU_LAYOUT
    layout = []
    _GPU_HWMON_DIR_CACHE.clear()
    for _card, device in devices:
        vendor_id = (_read_text(os.path.join(device, "vendor")) or "").lower()
        vendor = VENDOR_NAMES.get(vendor_id, "GPU")
        driver_path = os.path.realpath(os.path.join(device, "driver"))
        driver = os.path.basename(driver_path) if driver_path else None
        pci_id = _normalize_pci_id(os.path.basename(os.path.realpath(device)))
        pci_name = _pci_device_name(device)
        vendor_short = vendor_id[2:] if vendor_id.startswith("0x") else vendor_id
        fallback_id = ":".join(filter(None, (vendor_short,
                                                _pci_short_id(_read_text(os.path.join(device, "device"))))))
        name = (_read_text(os.path.join(device, "product_name")) or
                (f"{vendor} {pci_name}" if pci_name else None) or
                (f"{vendor} GPU ({fallback_id})" if fallback_id else f"{vendor} GPU"))
        layout.append({"device": device, "card": _card, "name": name, "source": "sysfs",
                       "pci_id": pci_id, "vendor": vendor, "driver": driver,
                       "apu": driver == "amdgpu" and _has_apu_sensor(device)})
    _SYSFS_GPU_SIGNATURE = signature
    _SYSFS_GPU_LAYOUT = layout
    return layout


def sysfs_gpus():
    gpus = []
    for static in _sysfs_gpu_layout():
        device = static["device"]
        busy = _gpu_util(device)
        if busy is None and static.get("vendor") == "Intel":
            busy = _intel_rc6_util(static.get("card"))
        mem_used, mem_total, vram_pct = _read_vram(device)
        temp_c, temp_source, power_watt, power_limit = _gpu_hwmon_values(device)
        gpus.append({
            **{key: value for key, value in static.items() if key not in ("device", "card")},
            "util": busy, "mem_used": mem_used, "mem_total": mem_total,
            "vram_pct": vram_pct, "power_watt": power_watt, "power_limit": power_limit,
            "temp_c": temp_c, "temp_source": temp_source,
        })
    return gpus


def _merge_gpu(primary, fallback):
    merged = dict(fallback)
    for key, value in primary.items():
        if value is not None:
            merged[key] = value
    merged["source"] = primary.get("source") or fallback.get("source")
    return merged


def collect_gpus(use_nvidia, wake=False):
    """Alle Grafikkarten; `wake` misst auch eine schlafende NVIDIA-Karte (weckt sie)."""
    global _LAST_GPU_DEBUG_STATE
    sysfs = sysfs_gpus()
    external = nvidia_gpus(wake) if use_nvidia else []
    remaining = list(sysfs)
    gpus = []
    for item in external:
        match = None
        if item.get("pci_id"):
            match = next((candidate for candidate in remaining
                          if candidate.get("pci_id") == item["pci_id"]), None)
        if match is None:
            match = next((candidate for candidate in remaining
                          if candidate.get("vendor") == "NVIDIA"), None)
        if match is not None:
            remaining.remove(match)
            gpus.append(_merge_gpu(item, match))
        else:
            gpus.append(item)
    gpus.extend(remaining)
    debug_state = (use_nvidia, tuple((item.get("pci_id"), item.get("source"), item.get("name"))
                                     for item in gpus))
    if debug_state != _LAST_GPU_DEBUG_STATE:
        log.debug("GPU-Quellen: nvidia=%s, sysfs=%s, Ergebnis=%s",
                  use_nvidia, len(sysfs), len(gpus))
        _LAST_GPU_DEBUG_STATE = debug_state
    if not gpus:
        return [], "keine GPU-Quelle gefunden"
    # Bei einer AMD-APU ist der PPT-Wert die CPU-/SoC-Leistung. Er zählt als CPU-Leistung und
    # wird nicht als eigenständige GPU-Leistung gewertet. Eine AMD-Steckkarte ist nie betroffen.
    for gpu in gpus:
        if (gpu.get("vendor") == "AMD" and gpu.get("driver") == "amdgpu"
                and gpu.get("source") == "sysfs" and (gpu.get("apu") or is_uma_gpu(gpu))):
            gpu["power_scope"] = "cpu"
            break
    return gpus, None


def _utc_timestamp():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _read_rapl_energy():
    """Liest den ersten zugänglichen CPU-Package-Energiezähler in Joule."""
    for directory, name in _powercap_zones():
        value = _read_float(os.path.join(directory, "energy_uj"))
        if value is not None and value >= 0:
            limit = _read_float(os.path.join(directory, "max_energy_range_uj"), 1e-6)
            return {"scope": f"cpu-package:{name}", "energy_j": value / 1_000_000.0,
                    "range_j": limit if limit and limit > 0 else None}
    return None


def _sysfs_gpu_power_sources():
    """Liefert AMD-GPU-Leistungspfade für die Energieintegration."""
    sources = []
    for static in _sysfs_gpu_layout():
        if static.get("vendor") != "AMD":
            continue
        device = static["device"]
        paths = []
        for hwmon in _gpu_hwmon_dirs(device):
            paths.extend(sorted(glob.glob(os.path.join(hwmon, "power*_average"))))
            paths.extend(sorted(glob.glob(os.path.join(hwmon, "power*_input"))))
        if paths:
            sources.append({"path": paths[0],
                            "scope": f"gpu:{static.get('pci_id') or static['name']}",
                            "source": "amd-sysfs"})
    return sources


class _NvidiaPowerReader:
    """Liest NVIDIA-Leistung kontinuierlich und integriert sie zeitlich."""
    def __init__(self, interval_ms=200):
        self.interval_ms = interval_ms
        self.process = None
        self.thread = None
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.values = {}

    def start(self):
        command = _nvidia_command()
        if not command:
            return False
        try:
            self.process = subprocess.Popen(
                [command, "--query-gpu=pci.bus_id,power.draw",
                 "--format=csv,noheader,nounits", f"--loop-ms={self.interval_ms}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1, close_fds=True)
        except OSError:
            return False
        self.thread = threading.Thread(target=self._read, name="llmtop-nvidia-energy",
                                       daemon=True)
        self.thread.start()
        return True

    def _read(self):
        try:
            for raw in self.process.stdout:
                if self.stop_event.is_set():
                    break
                values = next(csv.reader([raw]), [])
                if len(values) != 2:
                    continue
                pci_id = _normalize_pci_id(values[0])
                power = _number(values[1])
                if not pci_id or power is None or not math.isfinite(power) or power < 0:
                    continue
                now = time.monotonic()
                with self.lock:
                    item = self.values.get(pci_id)
                    if item is None:
                        self.values[pci_id] = {"power_w": power, "last_t": now,
                                               "energy_j": 0.0, "samples": 1}
                    else:
                        dt = max(0.0, now - item["last_t"])
                        item["energy_j"] += (item["power_w"] + power) * 0.5 * dt
                        item.update(power_w=power, last_t=now, samples=item["samples"] + 1)
        except (OSError, TypeError, ValueError):
            return

    def snapshot(self):
        """Liefert integrierte NVIDIA-Werte ohne den Leser zu beenden."""
        with self.lock:
            return [dict(item, pci_id=pci_id) for pci_id, item in self.values.items()]

    def stop(self):
        if self.process is None:
            return []
        self.stop_event.set()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=1.0)
        if self.thread is not None:
            self.thread.join(timeout=1.0)
        with self.lock:
            values = [dict(item, pci_id=pci_id) for pci_id, item in self.values.items()]
        try:
            self.process.stdout.close()
        except (AttributeError, OSError):
            pass
        return values


class EnergyMonitor:
    """Misst lokale Komponentenenergie während eines begrenzten Vorgangs."""
    def __init__(self, interval=0.2, use_nvidia=True, rapl_reader=None):
        self.interval = max(0.1, float(interval))
        self.use_nvidia = use_nvidia
        self.rapl_reader = rapl_reader
        self.started_at = None
        self.started_mono = None
        self.stop_event = threading.Event()
        self.thread = None
        self.amd_sources = []
        self.amd_values = {}
        self.rapl_start = None
        self.nvidia = _NvidiaPowerReader(round(self.interval * 1000)) if use_nvidia else None

    def start(self):
        self.started_at = _utc_timestamp()
        self.started_mono = time.monotonic()
        self.rapl_start = (self.rapl_reader.energy_snapshot()
                           if self.rapl_reader is not None else _read_rapl_energy())
        self.amd_sources = _sysfs_gpu_power_sources()
        if self.nvidia is not None:
            self.nvidia.start()
        self.thread = threading.Thread(target=self._sample_amd, name="llmtop-amd-energy",
                                       daemon=True)
        self.thread.start()
        return self

    def _sample_amd(self):
        while not self.stop_event.is_set():
            now = time.monotonic()
            for source in self.amd_sources:
                watt = _read_float(source["path"], 1e-6)
                if watt is None or not math.isfinite(watt) or watt < 0:
                    continue
                item = self.amd_values.get(source["scope"])
                if item is None:
                    self.amd_values[source["scope"]] = {
                        "source": source["source"], "scope": source["scope"],
                        "power_w": watt, "last_t": now, "energy_j": 0.0, "samples": 1}
                else:
                    dt = max(0.0, now - item["last_t"])
                    item["energy_j"] += (item["power_w"] + watt) * 0.5 * dt
                    item.update(power_w=watt, last_t=now, samples=item["samples"] + 1)
            self.stop_event.wait(self.interval)

    def _result(self, nvidia_values=(), rapl_end=None):
        """Erstellt einen aktuellen, nicht-destruktiven Energiestand."""
        finished_at = _utc_timestamp()
        sources = []
        for item in self.amd_values.values():
            sources.append({"source": item["source"], "scope": item["scope"],
                            "energy_j": item["energy_j"], "samples": item["samples"]})
        for item in nvidia_values:
            sources.append({"source": "nvidia-smi", "scope": f"gpu:{item['pci_id']}",
                            "energy_j": item["energy_j"], "samples": item["samples"]})
        if self.rapl_start and rapl_end and self.rapl_start["scope"] == rapl_end["scope"]:
            delta = rapl_end["energy_j"] - self.rapl_start["energy_j"]
            if delta < 0:  # Zähler ist übergelaufen und beginnt wieder bei 0
                limit = rapl_end.get("range_j") or self.rapl_start.get("range_j")
                delta = delta + limit if limit and limit >= self.rapl_start["energy_j"] else None
            if delta is not None:
                sources.append({"source": "rapl", "scope": rapl_end["scope"],
                                "energy_j": delta, "samples": 2})
        if not sources:
            return None
        has_rapl = any(item["source"] == "rapl" for item in sources)
        has_amd = any(item["source"] == "amd-sysfs" for item in sources)
        total = None if has_rapl and has_amd else sum(item["energy_j"] for item in sources)
        return {
            "energy_j": total,
            "energy_incremental_j": None,
            "energy_source": "component-telemetry",
            "energy_scope": "overlap-unknown" if total is None else "component-sum",
            "energy_sample_count": sum(item["samples"] for item in sources),
            "measurement_started_at": self.started_at,
            "measurement_finished_at": finished_at,
            "baseline_power_w": None,
            "duration_s": max(0.0, time.monotonic() - self.started_mono),
            "sources": sources,
        }

    def snapshot(self):
        """Liefert den bisher gemessenen Stand, ohne den Sampler zu beenden."""
        if self.started_mono is None:
            return None
        nvidia_values = self.nvidia.snapshot() if self.nvidia is not None else []
        rapl_end = (self.rapl_reader.energy_snapshot()
                    if self.rapl_reader is not None else _read_rapl_energy())
        return self._result(nvidia_values, rapl_end)

    def stop(self):
        if self.started_mono is None:
            return None
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=max(1.0, self.interval * 3))
        if self.nvidia is not None:
            nvidia_values = self.nvidia.stop()
        else:
            nvidia_values = []
        rapl_end = (self.rapl_reader.energy_snapshot()
                    if self.rapl_reader is not None else _read_rapl_energy())
        if self.rapl_reader is not None:
            self.rapl_reader.stop()
        return self._result(nvidia_values, rapl_end)


def fmt_bytes(n):
    if n is None:
        return "-"
    step = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if step < 1024 or unit == "TiB":
            return f"{step:.1f} {unit}"
        step /= 1024.0


def unload_text(secs):
    """Restzeit bis zum Entladen; sehr lange keep_alive gilt als dauerhaft."""
    if secs < 0:
        return "wird entladen"
    if secs >= 365 * 24 * 3600:
        return "dauerhaft geladen"
    if secs >= 24 * 3600:
        return f"entlädt in {secs // 86400} d {secs % 86400 // 3600} h"
    if secs >= 3600:
        return f"entlädt in {secs // 3600}:{secs % 3600 // 60:02d} h"
    return f"entlädt in {secs // 60}:{secs % 60:02d}"


def model_lines(model):
    d = model.get("details") or {}
    size = max(0, model.get("size") or 0)
    vram = max(0, min(size, model.get("size_vram") or 0)) if size else 0
    offload = (100.0 * vram / size) if size and model.get("vram_measured") is not False else None
    unload = "" if model.get("backend") == "strata" else "Entladezeit unbekannt"
    exp = model.get("expires_at")
    if exp:
        try:
            dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
            secs = int((dt - datetime.now(dt.tzinfo)).total_seconds())
            unload = unload_text(secs)
        except ValueError:
            pass
    line1 = (f"{model.get('name', '?')}  {d.get('parameter_size', '-')} "
             f"{d.get('quantization_level', '-')}  ctx {model.get('context_length', '-')}  "
             f"{model.get('runner', '-')}  {unload}")
    if offload is None:
        line2 = f"Speicher {fmt_bytes(size)} gesamt · VRAM-Anteil n/a"
    else:
        line2 = (f"Speicher {fmt_bytes(vram)} VRAM / {fmt_bytes(size)} gesamt  "
                 f"GPU {offload:.0f}%  CPU {100 - offload:.0f}%"
                 + ("  (am Prozess gemessen)" if model.get("size_estimated") else ""))
    return [line1.rstrip(), line2]


def bar(pct, width):
    if pct is None:
        return "[" + " " * width + "]"
    n = max(0, min(width, int(round(pct * width / 100.0))))
    return "[" + "#" * n + " " * (width - n) + "]"


# ------------------------------------------------------ Ollama-Verwaltung --
# Schreibende Ollama-Aufrufe für die Verwaltung in der Weboberfläche sowie das
# Auslesen der Serverkonfiguration (Umgebungsvariablen) aus Docker, systemd oder
# dem laufenden Prozess. Alles optional: Fehler werden als Text gemeldet.

OLLAMA_SETTINGS = (
    # Name, Standard, Wirkung
    ("OLLAMA_HOST", "127.0.0.1:11434", "Adresse und Port des Servers"),
    ("OLLAMA_MODELS", "~/.ollama/models", "Speicherort der Modelle"),
    ("OLLAMA_KEEP_ALIVE", "5m", "wie lange ein Modell nach der letzten Anfrage geladen bleibt (-1 = dauerhaft)"),
    ("OLLAMA_CONTEXT_LENGTH", "4096 (neuere Versionen: nach VRAM)", "Standard-Kontextfenster, wenn der Client kein num_ctx setzt"),
    ("OLLAMA_NUM_PARALLEL", "1", "parallele Anfragen je Modell; jede belegt eigenen KV-Cache"),
    ("OLLAMA_MAX_LOADED_MODELS", "3 × GPU-Anzahl", "gleichzeitig geladene Modelle"),
    ("OLLAMA_MAX_QUEUE", "512", "wartende Anfragen, bevor Ollama ablehnt"),
    ("OLLAMA_FLASH_ATTENTION", "0 (neuere Versionen: auto)", "Flash Attention; spart Speicher bei langem Kontext"),
    ("OLLAMA_KV_CACHE_TYPE", "f16", "KV-Cache-Typ: f16, q8_0 (halber Speicher) oder q4_0; braucht Flash Attention"),
    ("OLLAMA_GPU_OVERHEAD", "0", "reservierter VRAM je GPU in Bytes"),
    ("OLLAMA_SCHED_SPREAD", "0", "Modell auf alle GPUs verteilen statt auf möglichst wenige"),
    ("OLLAMA_LOAD_TIMEOUT", "5m", "Abbruch, wenn das Laden eines Modells hängt"),
    ("OLLAMA_ORIGINS", "localhost-Ursprünge", "zusätzlich erlaubte Browser-Ursprünge (CORS)"),
    ("OLLAMA_NOPRUNE", "0", "unbenutzte Blobs beim Start nicht löschen"),
    ("OLLAMA_DEBUG", "0", "ausführliche Serverprotokolle"),
    ("CUDA_VISIBLE_DEVICES", "alle", "sichtbare NVIDIA-GPUs (Index oder UUID)"),
    ("HIP_VISIBLE_DEVICES", "alle", "sichtbare AMD-GPUs"),
)
OLLAMA_SETTING_NAMES = frozenset(name for name, _default, _help in OLLAMA_SETTINGS)
_OLLAMA_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/:@]{0,254}$")


def valid_model_name(name):
    """Prüft einen Ollama-Modellnamen (z. B. qwen3:8b, hf.co/user/repo:Q4_K_M)."""
    return (isinstance(name, str) and bool(_OLLAMA_MODEL_RE.match(name))
            and ".." not in name and "//" not in name and not name.endswith(("/", ":")))


def ollama_request(host, method, path, payload=None, timeout=10.0):
    """JSON-Anfrage an Ollama; HTTP-Fehler werden zu ValueError mit Ollamas Meldung."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(host.rstrip("/") + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise ValueError(_ollama_error(exc)) from None
    if not raw.strip():
        return {}
    try:
        result = json.loads(raw.decode("utf-8"))
    except ValueError:
        # Gestreamte Antworten (NDJSON): letzte Zeile zählt.
        lines = [line for line in raw.decode("utf-8", "replace").splitlines() if line.strip()]
        result = json.loads(lines[-1]) if lines else {}
    if isinstance(result, dict) and result.get("error"):
        raise ValueError(str(result["error"]))
    return result if isinstance(result, dict) else {}


def _ollama_error(exc):
    try:
        detail = json.loads(exc.read().decode("utf-8", "replace") or "{}").get("error")
    except (ValueError, AttributeError, OSError):
        detail = None
    return f"Ollama HTTP {exc.code}" + (f": {detail}" if detail else "")


def ollama_stream(host, path, payload, timeout=600.0):
    """Liefert die NDJSON-Zeilen einer gestreamten Ollama-Antwort als Dicts."""
    request = urllib.request.Request(host.rstrip("/") + path, data=json.dumps(payload).encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json"})
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise ValueError(_ollama_error(exc)) from None
    with response:
        for line in response:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(item, dict):
                yield item


def keep_alive_value(text):
    """Wandelt -1/0/Sekunden in Zahlen; Dauern wie 10m bleiben Text (Ollama-Format)."""
    text = str(text).strip()
    if re.match(r"^-?\d+$", text):
        return int(text)
    if not re.match(r"^\d{1,5}(s|m|h)$", text):
        raise ValueError("keep_alive muss z. B. 10m, 1h, 300s, 0 oder -1 sein")
    return text


def is_local_host(host):
    """True, wenn die Ollama-Adresse auf diesen Rechner zeigt."""
    try:
        name = urllib.parse.urlsplit(normalize_host(host)).hostname or ""
    except ValueError:
        return False
    if name in ("localhost", "") or name.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return name == socket.gethostname()
    return address.is_loopback or str(address) in _local_ipv4_addresses()


def _parse_environment_line(value):
    env = {}
    try:
        parts = shlex.split(value)
    except ValueError:
        return env
    for part in parts:
        key, sep, val = part.partition("=")
        if sep and key:
            env[key] = val
    return env


def _read_env_file(path):
    env = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line and not line.startswith("#"):
                    env.update(_parse_environment_line(line.removeprefix("export ")))
    except OSError:
        pass
    return env


def _systemd_ollama_config(root="", home=None):
    """Liest Environment= aus Unit-Dateien und Drop-ins eines ollama.service.

    `root` und `home` dienen nur Tests (nachgebautes Dateisystem).
    """
    home = home or os.path.expanduser("~")
    bases = [("system", root + d) for d in ("/etc/systemd/system", "/run/systemd/system",
                                              "/usr/local/lib/systemd/system", "/usr/lib/systemd/system",
                                              "/lib/systemd/system")]
    bases.append(("user", os.path.join(home, ".config/systemd/user")))
    for scope, base in bases:
        unit = os.path.join(base, "ollama.service")
        if not os.path.isfile(unit):
            continue
        files = [unit]
        for drop_base, _ in ((b, s) for s, b in bases if s == scope):
            files.extend(sorted(glob.glob(os.path.join(drop_base, "ollama.service.d", "*.conf"))))
        env, readable = {}, []
        for path in dict.fromkeys(files):
            try:
                with open(path, encoding="utf-8") as handle:
                    lines = handle.read().splitlines()
            except OSError:
                continue
            readable.append(path)
            for line in lines:
                line = line.strip()
                if line.startswith("Environment="):
                    env.update(_parse_environment_line(line[len("Environment="):]))
                elif line.startswith("EnvironmentFile="):
                    env.update(_read_env_file(line[len("EnvironmentFile="):].lstrip("-")))
        return {"kind": "systemd", "scope": scope, "files": readable, "env": env,
                "detail": f"systemd-Dienst ollama.service ({'Benutzer' if scope == 'user' else 'System'})"}
    return None


def _docker_ollama_config(timeout=3.0):
    """Liest die Umgebung eines laufenden Ollama-Containers per docker inspect."""
    if not shutil.which("docker"):
        return None
    try:
        listed = subprocess.run(["docker", "ps", "--format", "{{.Names}}\t{{.Image}}"],
                                capture_output=True, text=True, timeout=timeout, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    names = [line.split("\t")[0] for line in listed.splitlines()
             if "\t" in line and "ollama" in line.split("\t")[1].lower()]
    if not names:
        return None
    try:
        raw = subprocess.run(["docker", "inspect", names[0], "--format", "{{json .}}"],
                             capture_output=True, text=True, timeout=timeout, check=True).stdout
        data = json.loads(raw)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    config = data.get("Config") or {}
    env = {}
    for item in config.get("Env") or []:
        key, sep, val = str(item).partition("=")
        if sep:
            env[key] = val
    labels = config.get("Labels") or {}
    mounts = [m.get("Source") for m in data.get("Mounts") or []
              if isinstance(m, dict) and m.get("Destination") == "/root/.ollama"]
    return {"kind": "docker", "container": names[0], "image": config.get("Image"), "env": env,
            "compose_file": labels.get("com.docker.compose.project.config_files"),
            "compose_service": labels.get("com.docker.compose.service"),
            "models_path": mounts[0] if mounts else None,
            "detail": f"Docker-Container {names[0]}"}


def _process_ollama_config():
    """Liest /proc/<pid>/environ eines lokalen `ollama serve`, sofern lesbar."""
    for proc in glob.glob("/proc/[0-9]*"):
        try:
            with open(os.path.join(proc, "cmdline"), "rb") as handle:
                cmd = handle.read().split(b"\0")
        except OSError:
            continue
        if not cmd or not os.path.basename(cmd[0]).startswith(b"ollama") or b"serve" not in cmd[1:]:
            continue
        pid = os.path.basename(proc)
        try:
            with open(os.path.join(proc, "environ"), "rb") as handle:
                raw = handle.read()
        except OSError:
            return {"kind": "process", "pid": int(pid), "env": None,
                    "detail": f"Prozess ollama serve (PID {pid}), Umgebung nicht lesbar"}
        env = {}
        for item in raw.split(b"\0"):
            key, sep, val = item.decode("utf-8", "replace").partition("=")
            if sep:
                env[key] = val
        return {"kind": "process", "pid": int(pid), "env": env,
                "detail": f"Prozess ollama serve (PID {pid})"}
    return None


def ollama_server_config(host):
    """Ermittelt Quelle und Umgebungsvariablen des Ollama-Servers (nur lokal möglich).

    Reihenfolge: Docker-Container, lesbarer Prozess, systemd-Unit-Dateien. Ollama
    selbst bietet keine API für seine Serverkonfiguration.
    """
    result = {"local": is_local_host(host), "source": None, "settings": []}
    found = None
    if result["local"]:
        process = _process_ollama_config()
        for probe in (_docker_ollama_config, lambda: process if process and process["env"] is not None else None,
                      _systemd_ollama_config):
            try:
                found = probe()
            except Exception as exc:  # pragma: no cover - Schutz, Quellen sind optional
                log.debug("Ollama-Konfigurationsquelle fehlgeschlagen: %s", exc)
                found = None
            if found:
                break
        if found is None and process:
            found = process
    env = (found or {}).get("env") or {}
    if found:
        result["source"] = {k: v for k, v in found.items() if k != "env"}
        result["source"]["env_readable"] = found.get("env") is not None
    result["settings"] = [{"name": name, "default": default, "help": text,
                           "value": env.get(name)} for name, default, text in OLLAMA_SETTINGS]
    result["other"] = sorted(k for k in env if k.startswith("OLLAMA_") and k not in OLLAMA_SETTING_NAMES)
    return result


def is_uma_gpu(gpu):
    """iGPU mit festem Speicherbereich (sysfs, ≤ 2 GiB): hohe Belegung ist dort normal."""
    total = gpu.get("mem_total") if isinstance(gpu, dict) else None
    return gpu.get("source") == "sysfs" and isinstance(total, (int, float)) and total <= 2048


def compute_gpus(gpus):
    """Karten, auf denen Modelle liegen können: ohne iGPU mit festem Speicher, falls es andere gibt."""
    gpus = [g for g in gpus or [] if isinstance(g, dict)]
    return [g for g in gpus if not is_uma_gpu(g)] or gpus


def primary_gpu(gpus):
    """Wichtigste GPU für Kompaktansichten: eigene Grafikkarte mit dem meisten Speicher."""
    gpus = [g for g in gpus or [] if isinstance(g, dict)]
    if not gpus:
        return None, None
    ranked = sorted(range(len(gpus)), key=lambda i: (not is_uma_gpu(gpus[i]),
                                                       gpus[i].get("mem_total") or 0), reverse=True)
    return ranked[0], gpus[ranked[0]]


def disk_free(path):
    """Freier und gesamter Platz des Dateisystems unter `path`; None, wenn nicht lesbar."""
    probe = os.path.expanduser(path) if path else None
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    try:
        usage = shutil.disk_usage(probe or "/")
    except OSError:
        return None
    return {"path": probe, "free": usage.free, "total": usage.total}
