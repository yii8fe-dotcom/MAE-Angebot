"""One proxy decision for every MAE connection to GitHub, and the Windows settings behind it.

The native Copilot runtime reads its proxy only from HTTP(S)_PROXY. It ignores the
Windows proxy settings that browsers and MAE's own model requests use. On a
computer whose Windows account routes through the company proxy without those
variables, the runtime therefore tried GitHub directly and failed, while the same
token worked on a computer that has the variables. MAE now hands the runtime the
same proxy its own requests use (see ``runtime_proxy_environment``).

A proxy variable is no proof of a working route either: older computers keep
addresses from an earlier network setup, or name a proxy that wants a login the
programs cannot perform. ``resolve`` therefore tests the variable's proxy and
falls back to the Windows route when GitHub answers there.
"""

import base64
import ctypes
import re
import socket
import ssl
import sys
import threading
import time
import urllib.request
from urllib.parse import unquote, urlsplit

GITHUB_API = "https://api.github.com/"
# GitHub's servers (api.github.com, *.githubcopilot.com) put this header on every
# answer, also on errors. A firewall or filter that answers in their place does not.
GITHUB_ANSWER_HEADER = "x-github-request-id"
_GITHUB_DOMAINS = ("github.com", "githubcopilot.com")
_CACHE_SECONDS = 300
_TUNNEL_SECONDS = 10
_cache: dict = {}
_cache_lock = threading.Lock()


def _cached(key, compute, lifetime=None):
    """``lifetime(value)`` may give one result a shorter life than the default."""
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and now - entry[0] < entry[2]:
            return entry[1]
    value = compute()
    with _cache_lock:
        _cache[key] = (now, value, lifetime(value) if lifetime else _CACHE_SECONDS)
    return value


def clear_cache():
    with _cache_lock:
        _cache.clear()


def redact(proxy):
    """A proxy address without user name or password, for logs and the trace."""
    if not proxy:
        return proxy
    parts = urlsplit(proxy if "://" in proxy else "http://" + proxy)
    host = parts.hostname or "?"
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    credentials = "[Anmeldedaten]@" if parts.username or parts.password else ""
    return f"{parts.scheme}://{credentials}{host}" + (f":{port}" if port else "")


def windows_settings():
    """The current Windows user's proxy settings (as browsers see them), or None elsewhere."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    class Config(ctypes.Structure):
        _fields_ = [
            ("auto_detect", wintypes.BOOL),
            ("pac_url", ctypes.c_void_p),
            ("proxy", ctypes.c_void_p),
            ("bypass", ctypes.c_void_p),
        ]

    winhttp = ctypes.WinDLL("winhttp", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel.GlobalFree.restype = ctypes.c_void_p
    winhttp.WinHttpGetIEProxyConfigForCurrentUser.argtypes = [ctypes.POINTER(Config)]
    winhttp.WinHttpGetIEProxyConfigForCurrentUser.restype = wintypes.BOOL
    config = Config()
    if not winhttp.WinHttpGetIEProxyConfigForCurrentUser(ctypes.byref(config)):
        return {"error": f"WinHTTP-Fehler {ctypes.get_last_error()}"}
    try:
        values = {
            name: ctypes.wstring_at(getattr(config, name)) if getattr(config, name) else None
            for name in ("pac_url", "proxy", "bypass")
        }
    finally:
        for name in ("pac_url", "proxy", "bypass"):
            if getattr(config, name):
                kernel.GlobalFree(getattr(config, name))
    return {
        "manual_proxy": values["proxy"] or None,
        "bypass": values["bypass"] or None,
        "pac_url": values["pac_url"] or None,
        "auto_detect": bool(config.auto_detect),
    }


def _first_proxy(value, scheme):
    """Pick the proxy for ``scheme`` from a WinHTTP list like 'a:80;https=b:8080'."""
    entries = [e.strip() for e in value.replace(" ", ";").split(";") if e.strip()]
    specific = [e.split("=", 1)[1] for e in entries if e.lower().startswith(scheme + "=")]
    generic = [e for e in entries if "=" not in e]
    choice = (specific or generic or [None])[0]
    if not choice:
        return None
    return choice if "://" in choice else "http://" + choice


_SCRIPT_ERRORS = {
    12180: "automatische Erkennung findet kein Proxy-Skript (ohne Firmen-Proxy-Skript normal)",
    12167: "Proxy-Skript konnte nicht geladen werden",
    12166: "Proxy-Skript enthält einen Fehler",
    12002: "Proxy-Skript hat nicht rechtzeitig geantwortet",
    12007: "Adresse des Proxy-Skripts nicht auflösbar",
}


def _script_error(code):
    return f"{_SCRIPT_ERRORS.get(code, 'Proxy-Skript nicht auswertbar')} (WinHTTP {code})"


def _script_proxy(url, settings):
    """Evaluate the Windows proxy script (PAC) or WPAD for one URL with WinHTTP."""
    from ctypes import wintypes

    class Options(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD),
            ("auto_detect_flags", wintypes.DWORD),
            ("pac_url", wintypes.LPCWSTR),
            ("reserved", ctypes.c_void_p),
            ("reserved2", wintypes.DWORD),
            ("auto_logon", wintypes.BOOL),
        ]

    class Info(ctypes.Structure):
        _fields_ = [
            ("access_type", wintypes.DWORD),
            ("proxy", ctypes.c_void_p),
            ("bypass", ctypes.c_void_p),
        ]

    winhttp = ctypes.WinDLL("winhttp", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GlobalFree.argtypes = [ctypes.c_void_p]
    winhttp.WinHttpOpen.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    winhttp.WinHttpOpen.restype = ctypes.c_void_p
    winhttp.WinHttpSetTimeouts.argtypes = [ctypes.c_void_p] + [ctypes.c_int] * 4
    winhttp.WinHttpGetProxyForUrl.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(Options),
        ctypes.POINTER(Info),
    ]
    winhttp.WinHttpGetProxyForUrl.restype = wintypes.BOOL
    winhttp.WinHttpCloseHandle.argtypes = [ctypes.c_void_p]
    session = winhttp.WinHttpOpen("MAE-Agent", 1, None, None, 0)
    if not session:
        return None, f"WinHTTP-Fehler {ctypes.get_last_error()}"
    try:
        winhttp.WinHttpSetTimeouts(session, 5000, 5000, 5000, 5000)
        options = Options()
        if settings.get("pac_url"):
            options.flags |= 0x2  # WINHTTP_AUTOPROXY_CONFIG_URL
            options.pac_url = settings["pac_url"]
        if settings.get("auto_detect"):
            options.flags |= 0x1  # WINHTTP_AUTOPROXY_AUTO_DETECT
            options.auto_detect_flags = 0x1 | 0x2  # DHCP and DNS
        options.auto_logon = True
        info = Info()
        if not winhttp.WinHttpGetProxyForUrl(
            session, url, ctypes.byref(options), ctypes.byref(info)
        ):
            return None, _script_error(ctypes.get_last_error())
        try:
            listed = ctypes.wstring_at(info.proxy) if info.proxy else ""
        finally:
            for pointer in (info.proxy, info.bypass):
                if pointer:
                    kernel.GlobalFree(pointer)
        if info.access_type != 3 or not listed:  # 3 = WINHTTP_ACCESS_TYPE_NAMED_PROXY
            return None, "Proxy-Skript: direkte Verbindung"
        return _first_proxy(listed, urlsplit(url).scheme), "Proxy-Skript"
    finally:
        winhttp.WinHttpCloseHandle(session)


def script_proxy(url, settings=None, timeout=8):
    """The proxy script's answer for ``url``: (proxy or None, explanation)."""
    settings = settings if settings is not None else _settings_or_none()
    if not settings or not (settings.get("pac_url") or settings.get("auto_detect")):
        return None, "kein Proxy-Skript eingerichtet"
    host = urlsplit(url).hostname or ""

    def compute():
        box, done = {}, threading.Event()

        def lookup():
            try:
                box["value"] = _script_proxy(url, settings)
            except Exception as exc:  # noqa: BLE001 — a lookup failure only means "unknown"
                box["value"] = None, f"Proxy-Skript nicht auswertbar ({type(exc).__name__})"
            finally:
                done.set()

        # A daemon thread: a hanging WPAD/PAC lookup can neither block this caller
        # beyond ``timeout`` nor keep MAE from exiting.
        threading.Thread(target=lookup, name="mae-proxy-script", daemon=True).start()
        if not done.wait(timeout):
            return None, f"Proxy-Skript hat nicht innerhalb von {timeout} s geantwortet"
        return box["value"]

    return _cached(("script", urlsplit(url).scheme, host), compute)


def github_host(host):
    host = (host or "").lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in _GITHUB_DOMAINS)


def foreign_answer(status, header_names):
    """Whether an answer for a GitHub host came from something else, e.g. a block page.

    GitHub's servers put a request id on every answer, also on errors. Only a server
    error is left open: during an outage GitHub's edge may answer without the id.
    """
    return status < 500 and GITHUB_ANSWER_HEADER not in {name.lower() for name in header_names}


def _tls_context():
    from .model_transport import _tls_context as shared

    return shared()


def _response_head(data):
    """(status, header names) of an HTTP response head, or (None, set()) if it is none."""
    lines = data.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
    match = re.match(r"HTTP/\d(?:\.\d)? (\d{3})\b", lines[0])
    if not match:
        return None, set()
    names = {line.split(":", 1)[0].strip().lower() for line in lines[1:] if ":" in line}
    return int(match.group(1)), names


def _direct_problem(raw, host, timeout):
    """Why an open TCP connection to ``host`` is still no usable direct route, or None.

    A firewall may accept the connection and block afterwards: it breaks off the
    TLS handshake or answers itself with a block page. So the route counts only
    with a trusted certificate and an answer of the service itself.
    """
    try:
        tls = _tls_context().wrap_socket(raw, server_hostname=host)
    except ssl.SSLCertVerificationError:
        return "Verbindung steht, aber das Zertifikat der Gegenstelle wird nicht anerkannt"
    except TimeoutError:
        return f"Verbindung steht, aber die Verschlüsselung kommt nicht zustande ({timeout} s)"
    except (OSError, ValueError):
        return "Verbindung steht, wird aber beim Verschlüsseln abgebrochen"
    head = b""
    with tls:
        try:
            tls.sendall(
                f"HEAD / HTTP/1.1\r\nHost: {host}\r\nUser-Agent: MAE-Agent\r\n"
                "Accept: */*\r\nConnection: close\r\n\r\n".encode("latin-1", "replace")
            )
            while b"\r\n\r\n" not in head and len(head) < 16384:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                head += chunk
        except OSError:
            pass  # judged by what arrived
    status, names = _response_head(head)
    if status is None:
        return "verschlüsselte Verbindung steht, aber es kommt keine Antwort"
    if github_host(host) and foreign_answer(status, names):
        return f"es antwortet nicht GitHub, sondern ein Filter im Netzwerk (HTTP {status})"
    return None


def direct_reachable(host, port=443, timeout=3):
    """Whether ``host`` can really be used without a proxy: (bool, explanation).

    On port 443 an open TCP connection is not enough, see ``_direct_problem``.
    """

    def compute():
        started = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=timeout) as raw:
                problem = _direct_problem(raw, host, timeout) if port == 443 else None
        except socket.gaierror:
            return False, "Name nicht auflösbar (DNS)"
        except TimeoutError:
            return False, f"keine Antwort innerhalb von {timeout} s"
        except ConnectionRefusedError:
            return False, "Verbindung abgewiesen"
        except OSError as exc:
            return False, f"nicht erreichbar ({type(exc).__name__})"
        if problem:
            return False, problem
        return True, f"direkt erreichbar ({time.monotonic() - started:.1f} s)"

    return _cached(("direct", host, port), compute)


def _tunnel_problem(raw, proxy, host, port):
    """Ask an HTTP proxy for a tunnel to ``host``: why it gives none, or None."""
    request = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\nUser-Agent: MAE-Agent\r\n"
    if proxy.username:
        login = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}".encode()
        request += f"Proxy-Authorization: Basic {base64.b64encode(login).decode()}\r\n"
    raw.sendall((request + "\r\n").encode("latin-1", "replace"))
    head = b""
    while b"\r\n\r\n" not in head and len(head) < 16384:
        chunk = raw.recv(4096)
        if not chunk:
            break
        head += chunk
    status, _ = _response_head(head)
    if status is None:
        return "der Proxy antwortet nicht wie ein Proxy"
    if status == 407:
        return "der Proxy verlangt eine Anmeldung (HTTP 407)"
    if not 200 <= status < 300:
        return f"der Proxy lehnt die Verbindung ab (HTTP {status})"
    return None


def proxy_reaches(proxy, host, port=443, timeout=4):
    """Whether ``host`` itself answers through ``proxy``: (True, False or None, explanation).

    The proxy has to open a tunnel, and over it the same must hold as on a direct
    route (``_direct_problem``). None: this kind of proxy (HTTPS, SOCKS) is not
    tested here and stays trusted.
    """
    parts = urlsplit(proxy if "://" in proxy else "http://" + proxy)
    try:
        address = (parts.hostname, parts.port or 80)
    except ValueError:
        address = (None, None)
    if parts.scheme != "http" or not address[0]:
        return None, "nicht geprüft (kein HTTP-Proxy)"

    def compute():
        started = time.monotonic()
        try:
            with socket.create_connection(address, timeout=timeout) as raw:
                # A proxy that first logs in upstream may take a while to open the tunnel.
                raw.settimeout(_TUNNEL_SECONDS)
                problem = _tunnel_problem(raw, parts, host, port) or _direct_problem(
                    raw, host, _TUNNEL_SECONDS
                )
        except socket.gaierror:
            return False, "der Name des Proxys ist nicht auflösbar (DNS)"
        except TimeoutError:
            return False, "der Proxy antwortet nicht rechtzeitig"
        except ConnectionRefusedError:
            return False, "der Proxy nimmt keine Verbindung an"
        except OSError as exc:
            return False, f"der Proxy ist nicht erreichbar ({type(exc).__name__})"
        if problem:
            return False, problem
        return True, f"kommt durch ({time.monotonic() - started:.1f} s)"

    # A proxy that failed is asked again soon: it may only have been restarting.
    return _cached(
        ("proxy", proxy, host, port), compute, lambda found: _CACHE_SECONDS if found[0] else 60
    )


def _settings_or_none():
    try:
        return _cached(("settings",), windows_settings)
    except Exception:  # noqa: BLE001 — missing WinHTTP means "no Windows settings"
        return None


_SCHEMES = {
    "ws": ("ws", "https", "http", "all"),
    "wss": ("wss", "https", "all"),
    "http": ("http", "all"),
    "https": ("https", "all"),
}


def _environment_proxies(env=None):
    """The proxy variables as urllib reads them, of ``env`` or of this process."""
    if env is None:
        return urllib.request.getproxies_environment()
    return {
        name.lower()[:-6]: value
        for name, value in env.items()
        if value and name.lower().endswith("_proxy")
    }


def _for_destination(proxies, scheme):
    value = next((proxies[s] for s in _SCHEMES[scheme] if proxies.get(s)), None)
    return ("http://" + value if "://" not in value else value) if value else None


def variable_proxy(url, env=None):
    """The proxy the environment variables name for ``url``, or None."""
    parsed = urlsplit(url)
    proxies = _environment_proxies(env)
    if urllib.request.proxy_bypass_environment(parsed.netloc.rsplit("@", 1)[-1], proxies):
        return None
    return _for_destination(proxies, parsed.scheme)


def resolve(url, env=None):
    """The proxy for one URL and where it came from: (proxy or None, source).

    Order: environment variables (with NO_PROXY), the manual Windows proxy
    (with its exceptions), and only if both are absent and GitHub itself does not
    answer on a direct connection, the Windows proxy script (PAC/WPAD). A computer
    on which a direct connection works keeps using it, as before.
    A proxy from a variable that does not get through to GitHub (an address from
    an earlier network setup, a login the programs cannot perform) gives way to
    the Windows route if GitHub answers there; without such a route it stays, so
    the failure names the configured proxy.
    The lookups may touch the network, so async callers run this in a thread.
    """
    parsed = urlsplit(url)
    host = parsed.netloc.rsplit("@", 1)[-1]
    proxies = _environment_proxies(env)
    if urllib.request.proxy_bypass_environment(host, proxies):
        return None, "bypass"
    configured = _for_destination(proxies, parsed.scheme)
    if not configured:
        return _windows_route(parsed, host, proxies)
    if parsed.scheme not in ("https", "wss"):
        return configured, "env"
    name, port = parsed.hostname or "", parsed.port or 443
    if proxy_reaches(configured, name, port)[0] is not False:
        return configured, "env"
    proxy, source = _windows_route(parsed, host, proxies)
    works = (
        proxy_reaches(proxy, name, port)[0] is True if proxy else direct_reachable(name, port)[0]
    )
    return (proxy, source) if works else (configured, "env")


def _windows_route(parsed, host, env_proxies):
    """The route without the environment variables: manual proxy, direct or proxy script."""
    registry = getattr(urllib.request, "getproxies_registry", None)
    system = (
        registry()
        if registry
        else {k: v for k, v in urllib.request.getproxies().items() if k not in env_proxies}
    )
    value = _for_destination(system, parsed.scheme)
    if not value:
        return _script_fallback(parsed)
    bypass = getattr(urllib.request, "proxy_bypass_registry", urllib.request.proxy_bypass)
    return (None, "bypass") if bypass(host) else (value, "system")


def _script_fallback(parsed):
    settings = _settings_or_none()
    if not settings or not (settings.get("pac_url") or settings.get("auto_detect")):
        return None, "none"
    hostname = parsed.hostname or ""
    port = parsed.port or (80 if parsed.scheme in ("http", "ws") else 443)
    reachable, _ = direct_reachable(hostname, port)
    if reachable:
        return None, "none"
    scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme, parsed.scheme)
    proxy, _ = script_proxy(f"{scheme}://{hostname}/", settings)
    return (proxy, "pac") if proxy else (None, "none")


_PROXY_VARIABLES = ("https_proxy", "all_proxy")
_ROUTE_VARIABLES = ("http_proxy", "https_proxy", "all_proxy")


def apply_environment(env, changes):
    """``env`` with ``changes``: names match without regard to case, None removes one."""
    names = {name.lower() for name in changes}
    result = {name: value for name, value in env.items() if name.lower() not in names}
    result.update({name: value for name, value in changes.items() if value is not None})
    return result


def runtime_proxy_environment(env):
    """Changes that give the Copilot runtime the proxy MAE itself uses.

    Returns (changes for ``apply_environment``, route description). Nothing changes
    when the Windows account's own HTTPS_PROXY/ALL_PROXY gets through or GitHub
    needs no proxy. A variable that does not get through is replaced by the route
    MAE found instead (see ``resolve``).
    """
    present = {k.lower(): v for k, v in env.items() if v}
    variable = next((k for k in env if k.lower() in _PROXY_VARIABLES and env[k]), None)
    proxy, source = resolve(GITHUB_API, env)
    if variable and source in ("env", "bypass"):
        return {}, {"source": "env", "proxy": redact(env[variable]), "variable": variable}
    if variable:
        changes = dict.fromkeys((name for name in env if name.lower() in _ROUTE_VARIABLES), None)
        if proxy:
            changes.update({"HTTPS_PROXY": proxy, "HTTP_PROXY": proxy})
        return changes, {
            "source": source,
            "proxy": redact(proxy) if proxy else None,
            "variable": "HTTPS_PROXY (von MAE gesetzt)" if proxy else None,
            "replaced": f"{variable}={redact(env[variable])}",
        }
    if not proxy:
        return {}, {"source": source, "proxy": None}
    added = {"HTTPS_PROXY": proxy}
    if not present.get("http_proxy"):
        added["HTTP_PROXY"] = proxy
    if "no_proxy" not in present:
        added["NO_PROXY"] = "localhost,127.0.0.1,::1"
    return added, {
        "source": source,
        "proxy": redact(proxy),
        "variable": "HTTPS_PROXY (von MAE gesetzt)",
    }
