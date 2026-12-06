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
falls back to the Windows route when GitHub answers there. If no configured
route gets through, a local login proxy (px at its usual address) is the last
candidate.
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
from pathlib import Path
from urllib.parse import unquote, urlsplit

GITHUB_API = "https://api.github.com/"
# GitHub's servers (api.github.com, *.githubcopilot.com) put this header on every
# answer, also on errors. A firewall or filter that answers in their place does not.
GITHUB_ANSWER_HEADER = "x-github-request-id"
_GITHUB_DOMAINS = ("github.com", "githubcopilot.com")
_CACHE_SECONDS = 300
# One proxy may take this long for tunnel, TLS and answer together; a local login
# proxy that is only a stand-in gets less. One route decision as a whole stays
# well below the 45 s the runtime start is given.
_TUNNEL_SECONDS = 8
_LOCAL_SECONDS = 4
_RESOLVE_SECONDS = 25
_cache: dict = {}
_computing: dict = {}
_cache_lock = threading.Lock()


def _cached(key, compute, lifetime=None):
    """One result per key until it expires; concurrent callers share one computation.

    ``lifetime(value)`` may give one result a shorter life than the default. The
    life starts when the result is there, not when its computation began.
    """

    def fresh():
        entry = _cache.get(key)
        return entry if entry and time.monotonic() < entry[0] else None

    with _cache_lock:
        entry = fresh()
        if entry:
            return entry[1]
        gate = _computing.setdefault(key, threading.Lock())
    with gate:
        with _cache_lock:
            entry = fresh()
            if entry:
                return entry[1]
        value = compute()
        with _cache_lock:
            now = time.monotonic()
            # Keys can hold a proxy address with its login: expired ones do not stay.
            for old in [k for k, (expires, _) in _cache.items() if expires <= now]:
                del _cache[old]
            _cache[key] = (now + (lifetime(value) if lifetime else _CACHE_SECONDS), value)
            _computing.pop(key, None)
    return value


def clear_cache():
    with _cache_lock:
        _cache.clear()


def report_failure(url, proxy):
    """A real connection over this route failed: its earlier success no longer counts."""
    parsed = urlsplit(url)
    name, port = parsed.hostname or "", parsed.port or 443
    key = ("proxy", proxy, name, port) if proxy else ("direct", name, port)
    with _cache_lock:
        entry = _cache.get(key)
        if entry and entry[1][0]:
            del _cache[key]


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


_TLS = None


def tls_context():
    """The platform trust store (Windows certificate store), not certifi alone.

    A proxy that inspects TLS presents a company certificate that is installed in
    the system store; the native runtime and the user's proxy test trust it. Every
    MAE connection to GitHub shares this one context.
    """
    global _TLS
    if _TLS is None:
        _TLS = ssl.create_default_context()
    return _TLS


def _response_head(head):
    """(status, header names) of one complete HTTP response head, (None, set()) if it is none."""
    lines = head.decode("latin-1").split("\r\n")
    match = re.match(r"HTTP/\d(?:\.\d)? (\d{3})\b", lines[0])
    if not match:
        return None, set()
    names = {line.split(":", 1)[0].strip().lower() for line in lines[1:] if ":" in line}
    return int(match.group(1)), names


def _limit(sock, end):
    """Let the next operation on ``sock`` wait no longer than until ``end``."""
    sock.settimeout(max(0.05, end - time.monotonic()))


def _read_head(sock, end):
    """The final response head arriving on ``sock`` before ``end``: (status, header names).

    A head counts only when it is complete. Interim answers (1xx, e.g. 103 Early
    Hints) are skipped. (None, set()) if no HTTP answer came.
    """
    data = b""
    while len(data) < 65536:
        while b"\r\n\r\n" in data:
            head, _, data = data.partition(b"\r\n\r\n")
            status, names = _response_head(head)
            if status is None or not 100 <= status < 200 or status == 101:
                return status, names
        if time.monotonic() >= end:
            break
        _limit(sock, end)
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return None, set()


def _direct_problem(raw, host, end):
    """Why an open TCP connection to ``host`` is still no usable direct route, or None.

    A firewall may accept the connection and block afterwards: it breaks off the
    TLS handshake or answers itself with a block page. So the route counts only
    with a trusted certificate and an answer of the service itself. Everything
    here has to be done by ``end``.
    """
    try:
        _limit(raw, end)
        tls = tls_context().wrap_socket(raw, server_hostname=host)
    except ssl.SSLCertVerificationError:
        return "Verbindung steht, aber das Zertifikat der Gegenstelle wird nicht anerkannt"
    except TimeoutError:
        return "Verbindung steht, aber die Verschlüsselung kommt nicht rechtzeitig zustande"
    except (OSError, ValueError):
        return "Verbindung steht, wird aber beim Verschlüsseln abgebrochen"
    with tls:
        try:
            _limit(tls, end)
            tls.sendall(
                f"HEAD / HTTP/1.1\r\nHost: {host}\r\nUser-Agent: MAE-Agent\r\n"
                "Accept: */*\r\nConnection: close\r\n\r\n".encode("latin-1", "replace")
            )
            status, names = _read_head(tls, end)
        except OSError:
            status, names = None, set()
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
                problem = (
                    _direct_problem(raw, host, time.monotonic() + timeout) if port == 443 else None
                )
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


def _tunnel_problem(raw, proxy, host, port, end):
    """Ask an HTTP proxy for a tunnel to ``host``: why it gives none, or None."""
    request = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\nUser-Agent: MAE-Agent\r\n"
    if proxy.username:
        login = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}".encode()
        request += f"Proxy-Authorization: Basic {base64.b64encode(login).decode()}\r\n"
    _limit(raw, end)
    raw.sendall((request + "\r\n").encode("latin-1", "replace"))
    status, _ = _read_head(raw, end)
    if status is None:
        return "der Proxy antwortet nicht wie ein Proxy"
    if status == 407:
        return "der Proxy verlangt eine Anmeldung (HTTP 407)"
    if not 200 <= status < 300:
        return f"der Proxy lehnt die Verbindung ab (HTTP {status})"
    return None


def proxy_reaches(proxy, host, port=443, timeout=4, patience=_TUNNEL_SECONDS):
    """Whether ``host`` itself answers through ``proxy``: (True, False or None, explanation).

    The proxy has to open a tunnel, and over it the same must hold as on a direct
    route (``_direct_problem``). ``timeout`` limits reaching the proxy, ``patience``
    everything after that together (a proxy that first logs in upstream may take a
    while). None: this address cannot be tested here (HTTPS or SOCKS proxy,
    unreadable address) and stays trusted.
    """
    try:
        parts = urlsplit(proxy if "://" in proxy else "http://" + proxy)
        address = (parts.hostname, parts.port or 80)
    except ValueError:
        return None, "nicht geprüft (Adresse nicht lesbar)"
    if parts.scheme != "http" or not address[0]:
        return None, "nicht geprüft (kein HTTP-Proxy)"

    def compute():
        started = time.monotonic()
        try:
            with socket.create_connection(address, timeout=timeout) as raw:
                end = time.monotonic() + patience
                problem = _tunnel_problem(raw, parts, host, port, end) or _direct_problem(
                    raw, host, end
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


# A local login proxy performs the company proxy's login for programs that cannot.
# It is tried last, and used only after GitHub answered through it: first where a
# running px listens, then at the address such proxies use by default. px runs as
# px.exe or pxw.exe, or as a Python interpreter in its own folder next to px.ini.
LOCAL_LOGIN_PROXIES = ("http://127.0.0.1:3128",)
_LOGIN_PROXY_PROGRAMS = ("px", "pxw")
_LOGIN_PROXY_FILE = "px.ini"


def is_named_program(programs, name, path, beside=None):
    """Whether a running program counts as one of ``programs`` (names without .exe).

    By its own name, by the name of its folder, or by the file ``beside`` lying there.
    """
    if name.rsplit(".", 1)[0].lower() in programs:
        return True
    if not path:
        return False
    folder = Path(path).parent
    return folder.name.lower() in programs or bool(beside and (folder / beside).is_file())


def listening_ports(programs, beside=None):
    """Where running programs listen: [(IPv4 address, port)], see ``is_named_program``.

    Windows only; an empty list elsewhere and whenever Windows gives no answer.
    """
    if sys.platform != "win32":
        return []
    try:
        return _listening_ports({name.lower() for name in programs}, beside)
    except Exception:  # noqa: BLE001 — a failed lookup only means "none found"
        return []


def _listening_ports(programs, beside):
    from ctypes import wintypes

    class Process(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("pid", wintypes.DWORD),
            ("heap", ctypes.c_size_t),
            ("module", wintypes.DWORD),
            ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD),
            ("priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260),
        ]

    class Listener(ctypes.Structure):  # MIB_TCPROW_OWNER_PID
        _fields_ = [
            ("state", wintypes.DWORD),
            ("address", wintypes.DWORD),
            ("port", wintypes.DWORD),
            ("remote_address", wintypes.DWORD),
            ("remote_port", wintypes.DWORD),
            ("pid", wintypes.DWORD),
        ]

    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    table.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
        wintypes.ULONG,
        ctypes.c_int,
        wintypes.ULONG,
    ]
    size = wintypes.DWORD(0)
    for _ in range(3):  # the table can grow between asking for its size and reading it
        buffer = ctypes.create_string_buffer(max(size.value, 4))
        # AF_INET, TCP_TABLE_OWNER_PID_LISTENER
        if table(buffer, ctypes.byref(size), False, 2, 3, 0) == 0:
            break
    else:
        return []
    count = wintypes.DWORD.from_buffer(buffer).value
    rows = (Listener * count).from_buffer(buffer, ctypes.sizeof(wintypes.DWORD))
    listeners = [
        (
            row.pid,
            socket.inet_ntoa(row.address.to_bytes(4, sys.byteorder)),
            socket.ntohs(row.port & 0xFFFF),
        )
        for row in rows
    ]
    if not listeners:
        return []

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Process)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Process)]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    names = {}
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return []
    try:
        entry = Process()
        entry.size = ctypes.sizeof(Process)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            names[entry.pid] = entry.name
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)

    def path(pid):
        """The program file of a process, or None where Windows does not tell this account."""
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            length = wintypes.DWORD(32768)
            text = ctypes.create_unicode_buffer(length.value)
            found = kernel.QueryFullProcessImageNameW(handle, 0, text, ctypes.byref(length))
            return text.value if found else None
        finally:
            kernel.CloseHandle(handle)

    wanted = {
        pid: is_named_program(programs, names.get(pid, ""), path(pid), beside)
        for pid in {pid for pid, _, _ in listeners}
    }
    return [(address, port) for pid, address, port in listeners if wanted[pid]]


def local_login_proxies():
    """Addresses to try as a local login proxy, a running px's own port first."""

    def compute():
        found = [
            f"http://{'127.0.0.1' if address == '0.0.0.0' else address}:{port}"
            for address, port in listening_ports(_LOGIN_PROXY_PROGRAMS, _LOGIN_PROXY_FILE)
        ]
        return tuple(dict.fromkeys([*found, *LOCAL_LOGIN_PROXIES]))

    return _cached(("local-login-proxies",), compute, lambda found: 60)


def route_works(url, route):
    """Whether GitHub answers over ``route`` (proxy or None, source): (True, False or None, text)."""
    parsed = urlsplit(url)
    name, port = parsed.hostname or "", parsed.port or 443
    return proxy_reaches(route[0], name, port) if route[0] else direct_reachable(name, port)


def _works(route, name, port):
    """True only when GitHub verifiably answers over ``route``."""
    proxy = route[0]
    found = proxy_reaches(proxy, name, port) if proxy else direct_reachable(name, port)
    return found[0] is True


def resolve(url, env=None):
    """The proxy for one URL and where it came from: (proxy or None, source).

    The configured route (``configured_route``: variables, then Windows) is used
    unless GitHub does not answer over it. Then the other routes Windows offers
    are tried, and last a local login proxy; each is used only if GitHub answers
    over it. A proxy exception is never overruled, also not by a stand-in.
    The lookups may touch the network, so async callers run this in a thread; one
    decision takes at most about ``_RESOLVE_SECONDS``.
    """
    parsed = urlsplit(url)
    deadline = time.monotonic() + _RESOLVE_SECONDS
    route = configured_route(url, env, deadline)
    if parsed.scheme not in ("https", "wss") or route[1] == "bypass":
        return route
    if route_works(url, route)[0] is not False:
        return route
    name, port = parsed.hostname or "", parsed.port or 443
    host = parsed.netloc.rsplit("@", 1)[-1]
    for other in _windows_routes(parsed, host, _environment_proxies(env), env is not None):
        if other[1] == "bypass" or time.monotonic() >= deadline:
            return route
        if other != route and _works(other, name, port):
            return other
    for candidate in local_login_proxies():
        if time.monotonic() >= deadline:
            break
        if candidate != route[0] and (
            proxy_reaches(candidate, name, port, patience=_LOCAL_SECONDS)[0] is True
        ):
            return candidate, "local"
    return route


def configured_route(url, env=None, deadline=None):
    """The route the computer's settings name for one URL: (proxy or None, source).

    Order: environment variables (with NO_PROXY), then the routes of Windows
    (``_windows_routes``). A computer on which a direct connection works keeps
    using it, as before.
    A proxy from a variable that does not get through to GitHub (an address from
    an earlier network setup, a login the programs cannot perform) gives way to
    the first Windows route over which GitHub answers; without such a route it
    stays, so the failure names the configured proxy.
    """
    parsed = urlsplit(url)
    host = parsed.netloc.rsplit("@", 1)[-1]
    proxies = _environment_proxies(env)
    if urllib.request.proxy_bypass_environment(host, proxies):
        return None, "bypass"
    configured = _for_destination(proxies, parsed.scheme)
    routes = _windows_routes(parsed, host, proxies, env is not None)
    if not configured:
        return next(routes)
    if parsed.scheme not in ("https", "wss"):
        return configured, "env"
    name, port = parsed.hostname or "", parsed.port or 443
    if proxy_reaches(configured, name, port)[0] is not False:
        return configured, "env"
    for route in routes:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if _works(route, name, port):
            return route
    return configured, "env"


def _windows_routes(parsed, host, env_proxies, explicit):
    """The routes Windows offers without the variables, in the order to use them.

    The manual proxy comes first, then what Windows does without it: direct, or
    the proxy script (PAC/WPAD) if GitHub itself does not answer directly. An
    exception for the host means direct and nothing else.
    """
    registry = getattr(urllib.request, "getproxies_registry", None)
    if registry:
        system = registry()
    elif explicit:
        system = {}  # an explicit environment is complete; this process's own is not consulted
    else:
        system = {k: v for k, v in urllib.request.getproxies().items() if k not in env_proxies}
    value = _for_destination(system, parsed.scheme)
    if value:
        bypass = getattr(urllib.request, "proxy_bypass_registry", urllib.request.proxy_bypass)
        if bypass(host):
            yield None, "bypass"
            return
        yield value, "system"
    yield _script_fallback(parsed)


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
    spelled = {k.lower(): k for k in env if env[k]}
    # The variable that decides for HTTPS: HTTPS_PROXY before ALL_PROXY, as in ``resolve``.
    variable = next((spelled[name] for name in _PROXY_VARIABLES if name in spelled), None)
    proxy, source = resolve(GITHUB_API, env)
    if source == "bypass":
        # NO_PROXY or a Windows exception covers GitHub; the runtime reads NO_PROXY itself.
        return {}, {"source": "bypass", "proxy": None}
    if variable and source == "env":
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
