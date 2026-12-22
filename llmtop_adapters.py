"""Adapter-Installation, Dienst-Erkennung und Onboarding für llmtop."""
import getpass
import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from llmtop_metrics import (
    CollectorService,
    DEFAULT_COLLECTOR_URL,
    _utc_now,
    collector_config,
    collector_listen_address,
    configured_collector_bind,
    load_dotenv,
    load_onboarding_config,
    onboarding_needed,
    open_webui_gateway,
    pi_adapter_state_path,
    write_onboarding_config,
)
from llmtop_sources import discover_services, normalize_host

OPEN_WEBUI_FUNCTION_ID = "llmtop_run_metrics"
LEGACY_OPEN_WEBUI_FUNCTION_IDS = ("otop_run_metrics",)
PI_ADAPTER_FILENAME = "llmtop_run_metrics.ts"


def hermes_adapter_state_path():
    """Privater Laufzeitpfad für das native Hermes-Plugin."""
    state_home = os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state"))
    return os.path.join(state_home, "llmtop", "hermes-collector.json")


def hermes_adapter_source_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "hermes", "llmtop-hermes-metrics")


def hermes_adapter_status():
    """Liest den lokalen Installationsstatus ohne Hermes- oder Providerdaten."""
    target = os.path.expanduser("~/.hermes/plugins/llmtop-hermes-metrics")
    return (os.path.isfile(os.path.join(target, "plugin.yaml")) and
            os.path.isfile(os.path.join(target, "__init__.py")))


def install_hermes_adapter():
    """Validiert und installiert das native Hermes-Plugin atomar."""
    source = hermes_adapter_source_dir()
    files = ("plugin.yaml", "__init__.py")
    if not all(os.path.isfile(os.path.join(source, name)) for name in files):
        raise OSError("Hermes-Adapterdateien fehlen")
    if not shutil.which("hermes"):
        raise OSError("hermes nicht gefunden")
    parent = os.path.expanduser("~/.hermes/plugins")
    os.makedirs(parent, mode=0o700, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".llmtop-hermes-", dir=parent)
    try:
        for name in files:
            with open(os.path.join(source, name), encoding="utf-8") as fh:
                content = fh.read()
            target = os.path.join(staging, name)
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.chmod(target, 0o600)
        check = subprocess.run(["hermes", "plugins", "doctor", staging, "--ci"],
                               capture_output=True, text=True, timeout=30)
        if check.returncode != 0:
            detail = (check.stderr or check.stdout or "Doctor fehlgeschlagen").strip()
            raise ValueError(detail[:400])
        target_dir = os.path.join(parent, "llmtop-hermes-metrics")
        os.makedirs(target_dir, mode=0o700, exist_ok=True)
        for name in files:
            temporary = os.path.join(target_dir, "." + name + ".new")
            with open(temporary, "w", encoding="utf-8") as fh:
                with open(os.path.join(staging, name), encoding="utf-8") as source_fh:
                    fh.write(source_fh.read())
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temporary, os.path.join(target_dir, name))
            os.chmod(os.path.join(target_dir, name), 0o600)
        enabled = subprocess.run(["hermes", "plugins", "enable", "llmtop-hermes-metrics"],
                                 capture_output=True, text=True, timeout=30)
        if enabled.returncode != 0:
            detail = (enabled.stderr or enabled.stdout or "Aktivierung fehlgeschlagen").strip()
            raise ValueError(detail[:400])
        return target_dir
    finally:
        for name in files:
            try:
                os.unlink(os.path.join(staging, name))
            except OSError:
                pass
        try:
            os.rmdir(staging)
        except OSError:
            pass


def pi_adapter_source_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "pi", PI_ADAPTER_FILENAME)


def ensure_pi_adapter():
    """Installiert den Pi-Adapter und dessen private Collector-Laufzeitdaten."""
    token, url = collector_config()
    if not token:
        return False
    # Nur bei installiertem Pi (~/.pi vorhanden): llmtop legt keine fremden
    # Konfigurationsverzeichnisse an.
    if not os.path.isdir(os.path.expanduser("~/.pi")):
        return False
    target_dir = os.path.expanduser("~/.pi/agent/extensions")
    target = os.path.join(target_dir, PI_ADAPTER_FILENAME)
    state = pi_adapter_state_path()
    try:
        with open(pi_adapter_source_path(), encoding="utf-8") as fh:
            source = fh.read()
        os.makedirs(target_dir, mode=0o700, exist_ok=True)
        os.makedirs(os.path.dirname(state), mode=0o700, exist_ok=True)
        for path, content in ((target, source),
                              (state, json.dumps({"collector_url": url,
                                                  "collector_token": token}, separators=(",", ":")))):
            try:
                with open(path, encoding="utf-8") as fh:
                    if fh.read() == content:
                        continue
            except OSError:
                pass
            directory = os.path.dirname(path)
            fd, temporary = tempfile.mkstemp(prefix=".llmtop-", dir=directory, text=True)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(content)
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
    except OSError:
        return False
    return True


def _write_runtime_collector_state(path, url, token):
    """Schreibt Adapter-Laufzeitdaten atomar und privat."""
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".collector-", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"collector_url": url, "collector_token": token}, fh,
                      separators=(",", ":"))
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


def ensure_local_collector():
    """Startet den lokalen Collector für den autonomen TUI-Betrieb."""
    token, url = collector_config()
    setup = load_onboarding_config()
    local_setup = bool(setup.get("collector_bind"))
    if token and url.rstrip("/") != DEFAULT_COLLECTOR_URL and not local_setup:
        return None
    if not token:
        token = secrets.token_urlsafe(32)
    bind = configured_collector_bind() or "127.0.0.1"
    service = CollectorService(bind=bind, token=token)
    if not service.start():
        return None
    advertised = url.rstrip("/") if url else f"http://{bind}:{service.port}"
    if advertised.endswith(":11435") and service.port != 11435:
        advertised = advertised.rsplit(":", 1)[0] + f":{service.port}"
    try:
        for state in (pi_adapter_state_path(), hermes_adapter_state_path()):
            _write_runtime_collector_state(state, advertised, token)
    except OSError:
        service.stop()
        return None
    return service


def docker_service_candidates():
    """Ermittelt veröffentlichte Ports bekannter Docker-Dienste."""
    result = []
    for name, kind, container_port in (("ollama", "ollama", "11434/tcp"),
                                       ("open-webui", "open-webui", "8080/tcp"),
                                       ("open-webui", "open-webui", "3000/tcp")):
        try:
            process = subprocess.run(
                ["docker", "inspect", name, "--format", "{{json .}}"],
                capture_output=True, text=True, timeout=3, check=True)
            data = json.loads(process.stdout)
            ports = ((data.get("NetworkSettings") or {}).get("Ports") or {}).get(container_port) or []
            urls = []
            for binding in ports:
                host_port = binding.get("HostPort") if isinstance(binding, dict) else None
                if not host_port:
                    continue
                host_ip = binding.get("HostIp") if isinstance(binding, dict) else None
                host_ip = host_ip if host_ip and host_ip not in ("0.0.0.0", "::") else "127.0.0.1"
                if ":" in host_ip and not host_ip.startswith("["):
                    host_ip = f"[{host_ip}]"
                urls.append(f"http://{host_ip}:{host_port}")
            if urls:
                result.append((kind, urls))
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, TypeError):
            continue
    return result


def _same_service(first, second):
    """Vergleicht zwei Dienstadressen; `localhost` und `127.0.0.1` gelten als gleich."""
    def key(url):
        parsed = urllib.parse.urlsplit(normalize_host(url))
        host = (parsed.hostname or "").casefold()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return parsed.scheme, "127.0.0.1" if host == "localhost" else host, port
    try:
        return key(first) == key(second)
    except ValueError:
        return False


def open_webui_config():
    load_dotenv()
    setup = load_onboarding_config()
    stored_url = setup.get("open_webui_url") or "http://127.0.0.1:3000"
    url = normalize_host(os.environ.get("OPEN_WEBUI_URL") or stored_url)
    key = os.environ.get("OPEN_WEBUI_API_KEY", "")
    if not key and setup.get("open_webui_api_key"):
        # Der gespeicherte Admin-Key geht nur an die Adresse, für die er eingegeben wurde.
        if not _same_service(url, stored_url):
            raise ValueError(f"OPEN_WEBUI_URL weicht von der gespeicherten Adresse ab; für {url} "
                             "OPEN_WEBUI_API_KEY setzen oder --setup ausführen")
        key = setup["open_webui_api_key"]
    token, _ = collector_config()
    if not key:
        raise ValueError("OPEN_WEBUI_API_KEY fehlt (.env oder Umgebung)")
    if not token:
        raise ValueError("LLMTOP_COLLECTOR_TOKEN fehlt (.env oder Umgebung)")
    return url, key, token


def open_webui_api(url, key, method, path, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url.rstrip("/") + path, data=data,
                                     headers={"Authorization": "Bearer " + key,
                                              "Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            detail = json.loads(raw).get("detail", "")
        except (json.JSONDecodeError, AttributeError):
            detail = ""
        raise ValueError(f"Open-WebUI-API HTTP {exc.code}{': ' + str(detail) if detail else ''}")


def _select_onboarding_candidate(label, candidates, current=None):
    """Fragt eine gefundene URL ab; Eingaben bleiben bewusst textbasiert."""
    if candidates:
        print(f"{label} gefunden:")
        for index, candidate in enumerate(candidates, 1):
            marker = " *" if candidate.get("url") == current else ""
            print(f"  {index}) {candidate['url']} [{candidate.get('source', '?')}]" + marker)
        choice = input(f"{label} auswählen [1], m=manuell, s=überspringen: ").strip().lower()
        if not choice:
            return candidates[0]["url"]
        if choice == "s":
            return None
        if choice == "m":
            value = input(f"{label}-URL: ").strip()
            return normalize_host(value) if value else None
        try:
            return candidates[int(choice) - 1]["url"]
        except (ValueError, IndexError):
            print("Ungültige Auswahl; automatische Vorauswahl wird verwendet.")
            return candidates[0]["url"]
    value = input(f"Keine {label}-Instanz gefunden. URL eingeben oder Enter zum Überspringen: ").strip()
    return normalize_host(value) if value else None


def _validate_open_webui_key(url, key):
    try:
        open_webui_api(url, key, "GET", f"/api/v1/functions/id/{OPEN_WEBUI_FUNCTION_ID}")
        return True
    except ValueError as exc:
        return "HTTP 404" in str(exc)
    except (OSError, urllib.error.URLError):
        return False


def _local_address_for_url(url):
    """Ermittelt die lokale Quelladresse zur Erreichbarkeit eines LAN-Ziels."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname
        if not host or host in ("localhost", "127.0.0.1", "::1"):
            return "127.0.0.1"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((host, parsed.port or 80))
            address = sock.getsockname()[0]
        return address if address and address != "0.0.0.0" else "127.0.0.1"
    except (OSError, TypeError, ValueError):
        return "127.0.0.1"


def run_onboarding(force=False):
    """Führt das interaktive Erststart-Onboarding aus."""
    config = load_onboarding_config()
    if not force and not onboarding_needed():
        return config
    print("\nllmtop Erstkonfiguration")
    print("Suche lokale, Docker- und erreichbare LAN-Instanzen (kann einige Sekunden dauern) ...", flush=True)
    discovered = discover_services(docker_service_candidates(), include_lan=True)
    ollama_url = _select_onboarding_candidate(
        "Ollama", discovered["ollama"], config.get("ollama_url"))
    if ollama_url:
        config["ollama_url"] = ollama_url
    webui_url = _select_onboarding_candidate(
        "Open WebUI", discovered["open-webui"], config.get("open_webui_url"))
    previous_webui = config.get("open_webui_url")
    if webui_url:
        if previous_webui and not _same_service(webui_url, previous_webui):
            config.pop("open_webui_api_key", None)  # Key der alten Adresse nicht weiterverwenden
        config["open_webui_url"] = webui_url
        load_dotenv()
        key = os.environ.get("OPEN_WEBUI_API_KEY", "")
        if not key and previous_webui and _same_service(webui_url, previous_webui):
            key = config.get("open_webui_api_key", "")
        for _attempt in range(3):
            if not key:
                key = getpass.getpass("Open-WebUI-Admin-API-Key (leer = überspringen): ")
            if not key:
                break
            if _validate_open_webui_key(webui_url, key):
                config["open_webui_api_key"] = key
                break
            print("API-Key konnte nicht bestätigt werden.")
            key = ""
        if not config.get("open_webui_api_key"):
            config.pop("open_webui_url", None)
            print("Open WebUI wird ohne gültigen API-Key übersprungen.")

    selected_webui = config.get("open_webui_url")
    if selected_webui:
        bind = _local_address_for_url(selected_webui)
        config["collector_bind"] = bind
        if bind != "127.0.0.1":
            config["collector_url"] = f"http://{bind}:11435"
    config["completed_at"] = _utc_now()
    write_onboarding_config(config)
    print("Onboarding gespeichert.")
    return config


def print_discovery():
    """Gibt Discovery-Ergebnisse ohne Konfigurationsänderung aus."""
    discovered = discover_services(docker_service_candidates(), include_lan=True)
    for label, key in (("Ollama", "ollama"), ("Open WebUI", "open-webui")):
        print(label + ":")
        if not discovered[key]:
            print("  keine Instanz gefunden")
        for candidate in discovered[key]:
            print(f"  {candidate['url']} [{candidate.get('source', '?')}]" )


def filter_source_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "open_webui", "llmtop_run_metrics.py")


def open_webui_adapter_ready():
    """Prüft, ob der llmtop-Filter vorhanden, aktiv und global ist."""
    url, key, _collector_token = open_webui_config()
    try:
        _status, function = open_webui_api(
            url, key, "GET", f"/api/v1/functions/id/{OPEN_WEBUI_FUNCTION_ID}")
    except ValueError as exc:
        # Die geprüften Open-WebUI-Versionen antworten bei fehlender Function
        # teils mit 401 statt 404. Beide Fälle bedeuten hier: installieren.
        if "HTTP 401" in str(exc) or "HTTP 404" in str(exc):
            return False
        raise
    if not isinstance(function, dict) or not function.get("is_active") or not function.get("is_global"):
        return False
    try:
        with open(filter_source_path(), encoding="utf-8") as fh:
            return function.get("content") == fh.read()
    except OSError:
        return False


def disable_legacy_open_webui_adapters(url, key):
    """Deaktiviert frühere llmtop/otop-Adapter, die Runs doppelt melden."""
    for function_id in LEGACY_OPEN_WEBUI_FUNCTION_IDS:
        try:
            _status, function = open_webui_api(
                url, key, "GET", f"/api/v1/functions/id/{function_id}")
        except ValueError as exc:
            if "HTTP 401" in str(exc) or "HTTP 404" in str(exc):
                continue
            raise
        if not isinstance(function, dict):
            continue
        if function.get("is_active"):
            open_webui_api(url, key, "POST", f"/api/v1/functions/id/{function_id}/toggle")
        if function.get("is_global"):
            open_webui_api(url, key, "POST", f"/api/v1/functions/id/{function_id}/toggle/global")


def ensure_open_webui_adapter():
    """Installiert den Filter und deaktiviert alte Adapter bei lokaler Konfiguration.

    Diese Funktion ist für den asynchronen TUI-Start gedacht. Fehler bleiben
    absichtlich lokal: Ein nicht erreichbares Open WebUI beeinträchtigt weder
    den Monitor noch den Collector.
    """
    try:
        url, key, _collector_token = open_webui_config()
        disable_legacy_open_webui_adapters(url, key)
        if open_webui_adapter_ready():
            return "bereit"
        action, _function_id = install_open_webui_adapter()
        return action
    except (OSError, ValueError, urllib.error.URLError):
        return None


def collector_url_for_webui(webui_url, collector_token, port, gateway=None):
    """Wählt die aus der WebUI erreichbare Collector-Adresse."""
    _token, configured_url = collector_config()
    if gateway:
        return f"http://{gateway}:{port}"
    setup_url = load_onboarding_config().get("collector_url")
    if setup_url:
        return setup_url.rstrip("/")
    return configured_url.rstrip("/") or f"http://127.0.0.1:{port}"


def install_open_webui_adapter():
    """Installiert Filter, Valves und Aktivierung idempotent über die Admin-API."""
    url, key, collector_token = open_webui_config()
    disable_legacy_open_webui_adapters(url, key)
    gateway = open_webui_gateway()
    with open(filter_source_path(), encoding="utf-8") as fh:
        content = fh.read()
    function_id = OPEN_WEBUI_FUNCTION_ID
    try:
        _status, function = open_webui_api(url, key, "GET", f"/api/v1/functions/id/{function_id}")
    except ValueError as exc:
        if "HTTP 401" not in str(exc) and "HTTP 404" not in str(exc):
            raise
        function = None
    if function is None:
        _status, function = open_webui_api(url, key, "POST", "/api/v1/functions/create", {
            "id": function_id, "name": "llmtop Run Metrics", "content": content,
            "meta": {"description": "Datensparsame Ollama-Runmetriken für llmtop"}})
        action = "installiert"
    else:
        _status, function = open_webui_api(url, key, "POST", f"/api/v1/functions/id/{function_id}/update", {
            "id": function_id, "name": "llmtop Run Metrics", "content": content,
            "meta": {"description": "Datensparsame Ollama-Runmetriken für llmtop"}})
        action = "aktualisiert"
    port = collector_listen_address()[1]
    callback_url = collector_url_for_webui(url, collector_token, port, gateway)
    open_webui_api(url, key, "POST", f"/api/v1/functions/id/{function_id}/valves/update", {
        "collector_url": callback_url, "collector_token": collector_token})
    if not function.get("is_active"):
        _status, function = open_webui_api(url, key, "POST", f"/api/v1/functions/id/{function_id}/toggle")
    if not function.get("is_global"):
        _status, function = open_webui_api(url, key, "POST", f"/api/v1/functions/id/{function_id}/toggle/global")
    return action, function_id
