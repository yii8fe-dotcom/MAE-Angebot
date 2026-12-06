"""Step-by-step record of one Copilot connection check.

Each step says what was checked, what came out and, for a failure, why and how to
fix it. Besides the Copilot runtime's own answers, MAE asks GitHub directly over
the same network route (is GitHub reachable, does GitHub accept the token, does
Copilot accept it), so a failure can be pinned to the network, the token, the
Copilot access, a company policy or the runtime. The token itself never appears:
only its type, length and a short fingerprint for comparing two computers.
"""

import asyncio
import hashlib
import json
import logging
import os
import platform
import re
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from app.adapters.outbound.copilot import system_proxy

MAX_TRACES = 10
_dropped_environment: list[str] = []
_lock = threading.Lock()
_log = logging.getLogger(__name__)
GITHUB_API = "https://api.github.com"
COPILOT_TOKEN_HELP = (
    "Auf github.com unter Settings → Developer settings → Fine-grained tokens einen neuen Token "
    "anlegen (am einfachsten über „GitHub-Zugang erstellen“ in MAE): Resource owner = dein "
    "eigenes Konto, unter „Account permissions“ die Berechtigung „Copilot Requests“. "
    "Repository-Zugriff spielt keine Rolle. Danach in MAE „Zugang entfernen“ und den neuen "
    "Token vollständig einfügen."
)

_STEP_ORDER = [
    "app",
    "token",
    "environment",
    "windows_proxy",
    "policy",
    "route",
    "github",
    "github_reachable",
    "github_token",
    "copilot_access",
    "runtime_start",
    "runtime_auth",
    "models",
]
_ORIGINS = {
    "settings_window": "Einstellungsfenster",
    "browser": "Browseroberfläche",
    "terminal": "Prüfskript im Terminal",
}
# Wording of the runtime's own network failures (Rust/hyper, Windows sockets, proxy, TLS).
_NETWORK_HINTS = (
    "error sending request",
    "tcp connect error",
    "failed to lookup address",
    "dns error",
    "getaddrinfo",
    "connection timed out",
    "network is unreachable",
    "no route to host",
    "os error 10060",
    "os error 10061",
    "os error 10065",
    "proxy",
    "tunnel",
    "certificate",
    "unknownissuer",
    "unknown issuer",
)

_STATUS_LABEL = {
    "ok": "OK",
    "warning": "HINWEIS",
    "failed": "FEHLER",
    "info": "INFO",
    "skipped": "ÜBERSPRUNGEN",
}


def remember_dropped_environment(names):
    """Names of other GitHub tools' variables MAE removed at startup (desktop_runtime.prepare)."""
    with _lock:
        _dropped_environment[:] = sorted(names)


_TOKEN = re.compile(r"(?:github_pat_|gh[opusr]_)[A-Za-z0-9_]{8,}")


def clean(text, limit=900, token=None):
    """Readable text without credentials: tokens, passwords and proxy logins removed."""
    if not isinstance(text, str) or not text.strip():
        return None
    if token:
        text = text.replace(token, "[Token]")
    text = _TOKEN.sub("[Token]", text)
    text = re.sub(r"(?i)\b(bearer|token)\s+[A-Za-z0-9._~+/=-]{16,}", r"\1 [Token]", text)
    text = re.sub(
        r"(?i)\b(authorization|password|passwd|secret)\s*[:=]\s*\S+", r"\1=[entfernt]", text
    )
    text = re.sub(r"://[^/\s:@]+:[^/\s@]+@", "://[Anmeldedaten]@", text)
    text = re.sub(r"[A-Za-z0-9+/_-]{48,}={0,2}", "[entfernt]", text)
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")


def token_facts(token):
    kinds = {
        "github_pat_": "fein abgestufter persönlicher Token (github_pat_)",
        "gho_": "OAuth-Token (gho_)",
        "ghu_": "GitHub-App-Benutzertoken (ghu_)",
        "ghp_": "klassischer Token (ghp_), von Copilot nicht unterstützt",
    }
    kind = next((label for prefix, label in kinds.items() if token.startswith(prefix)), "unbekannt")
    return {
        "Art": kind,
        "Länge": f"{len(token)} Zeichen",
        # 12 hex digits of SHA-256: enough to see whether two computers use the same
        # token, useless for reconstructing it.
        "Kennung zum Vergleichen": hashlib.sha256(token.encode()).hexdigest()[:12],
        "Gespeichert": "verschlüsselt im Windows-Konto (DPAPI)"
        if getattr(sys, "frozen", False)
        else "Umgebungsvariable COPILOT_GITHUB_TOKEN",
    }


_CERTIFICATE_VARIABLES = (
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
)


def environment_facts(env=None):
    env = os.environ if env is None else env
    proxies = {
        key: (clean(value, 300) if key.lower() == "no_proxy" else system_proxy.redact(value))
        for key, value in sorted(env.items())
        if key.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy") and value
    }
    certificates = {}
    for key in _CERTIFICATE_VARIABLES:
        value = env.get(key)
        if value:
            certificates[key] = (
                "gesetzt, Datei/Ordner vorhanden"
                if Path(value).exists()
                else "gesetzt, Datei/Ordner fehlt"
            )
    others = sorted(
        key
        for key in env
        if key.upper().startswith(("COPILOT_", "GH_", "GITHUB_"))
        and key.upper() != "COPILOT_GITHUB_TOKEN"
    )
    with _lock:
        dropped = list(_dropped_environment)
    return {
        "Proxy-Variablen": proxies or "keine",
        "Zertifikat-Variablen": certificates or "keine",
        "Von MAE beim Start entfernt": dropped or "nichts",
        "Weitere GitHub/Copilot-Variablen": others or "keine",
    }


def policy_facts():
    """Copilot device policies the runtime reads (registry, managed-settings file)."""
    found = {}
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Policies\GitHubCopilot"
            ) as key:
                values = {}
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    shown = value if name.lower() == "forceloginorgs" else "gesetzt"
                    values[name] = clean(str(shown), 300)
                found[r"HKLM\SOFTWARE\Policies\GitHubCopilot"] = values or "Schlüssel ohne Werte"
        except OSError:
            pass
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Policies\GitHub\Copilot"
            ) as key:
                subkeys = []
                index = 0
                while True:
                    try:
                        subkeys.append(winreg.EnumKey(key, index))
                    except OSError:
                        break
                    index += 1
                found[r"HKLM\SOFTWARE\Policies\GitHub\Copilot"] = (
                    subkeys or "Schlüssel ohne Unterschlüssel"
                )
        except OSError:
            pass
    settings_file = (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "GitHubCopilot"
        / "managed-settings.json"
    )
    try:
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        keys = sorted(data) if isinstance(data, dict) else []
        entry = {"Einträge": keys or "keine"}
        if isinstance(data, dict) and "forceLoginOrgs" in data:
            entry["forceLoginOrgs"] = clean(json.dumps(data["forceLoginOrgs"]), 300)
        found[str(settings_file)] = entry
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        found[str(settings_file)] = f"vorhanden, nicht lesbar ({type(exc).__name__})"
    return found


def _network_reason(exc):
    from app.adapters.outbound.copilot.model_transport import _failure_reason

    text = str(exc).lower()
    if "407" in text or "proxy authentication" in text:
        return "proxy_auth"
    return _failure_reason(exc)


_NETWORK_TEXT = {
    "proxy_auth": "Der Proxy verlangt eine Anmeldung (HTTP 407).",
    "proxy_error": "Der Proxy hat die Verbindung abgelehnt.",
    "certificate_verification": "Das Zertifikat der Gegenstelle wird nicht anerkannt "
    "(häufig TLS-Prüfung im Firmennetz ohne installiertes Firmenzertifikat).",
    "dns_error": "Der Name lässt sich nicht auflösen (DNS).",
    "timeout": "Keine Antwort innerhalb der Wartezeit.",
    "connection_refused": "Die Verbindung wurde abgewiesen.",
    "connection_reset": "Die Verbindung wurde unterbrochen (oft Proxy oder Firewall).",
    "abrupt_tls_close": "Die Verbindung wurde beim Verschlüsseln abgebrochen (oft Proxy oder Firewall).",
    "tls_error": "Fehler beim Aufbau der verschlüsselten Verbindung.",
    "handshake_error": "Fehler beim Verbindungsaufbau.",
    "stream_interrupted": "Die Antwort brach ab.",
    "connection_error": "Die Verbindung ist fehlgeschlagen.",
}


async def _get(http, path, token):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    started = time.monotonic()
    try:
        response = await http.get(GITHUB_API + path, headers=headers)
    except Exception as exc:  # noqa: BLE001 — every failure becomes a classified result
        reason = _network_reason(exc)
        return {
            "status": None,
            "seconds": round(time.monotonic() - started, 2),
            "reason": reason,
            "error": _NETWORK_TEXT.get(reason, _NETWORK_TEXT["connection_error"]),
            "technical": clean(f"{type(exc).__name__}: {exc}", 400, token),
        }
    try:
        body = response.json()
    except ValueError:
        body = None
    return {
        "status": response.status_code,
        "seconds": round(time.monotonic() - started, 2),
        "body": body if isinstance(body, dict) else None,
        "headers": {
            key: clean(value, 300, token)
            for key, value in response.headers.items()
            if key.lower()
            in (
                "github-authentication-token-expiration",
                "x-github-sso",
                "x-accepted-github-permissions",
                "x-github-request-id",
                "server",
                "via",
            )
        },
    }


async def github_probes(token, proxy):
    """Ask GitHub directly, over ``proxy``: reachable? token accepted? Copilot enabled?"""
    import httpx

    async with httpx.AsyncClient(
        proxy=proxy,
        verify=system_proxy.tls_context(),
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(12.0, connect=8.0),
        headers={
            "User-Agent": "MAE-Agent-Verbindungspruefung",
            "Accept": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    ) as http:
        reach = await _get(http, "/", None)
        if reach["status"] is None:
            return {"reach": reach}
        reach["foreign"] = system_proxy.foreign_answer(reach["status"], reach["headers"])
        reach["verified"] = any(
            name.lower() == system_proxy.GITHUB_ANSWER_HEADER for name in reach["headers"]
        )
        if not reach["verified"]:
            # Not shown to be GitHub's answer (a filter's page, or a server error
            # without GitHub's id): whoever answered does not get the token.
            return {"reach": reach}
        user = await _get(http, "/user", token)
        copilot = await _get(http, "/copilot_internal/user", token)
    return {"reach": reach, "user": user, "copilot": copilot}


class ConnectionTrace:
    def __init__(self, release=None, origin=None):
        self.started = time.monotonic()
        self.token = ""
        self.data = {
            "schema": 1,
            "id": uuid4().hex,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "release": release,
            "origin": origin,
            "connected": False,
            "steps": [],
            "verdict": None,
        }
        self.runtime_route = None
        self.probe_route = None
        self.probes = None
        self.auth = None
        self.error = None
        self.error_phase = None

    def step(self, key, title, status, summary, facts=None):
        self.data["steps"].append(
            {
                "key": key,
                "title": title,
                "status": status,
                "summary": summary,
                "facts": facts or {},
                "after_seconds": round(time.monotonic() - self.started, 2),
            }
        )

    def find(self, key):
        return next((s for s in self.data["steps"] if s["key"] == key), None)

    # Local facts (no network): version, token, environment, proxy, policy.
    def collect_local(self, token):
        self.token = token
        self.step(
            "app",
            "MAE und Windows",
            "info",
            f"MAE {self.data['release'] or 'Entwicklungsstand'} auf {platform.platform()}",
            {
                "Python": platform.python_version(),
                "Paket": "installiert" if getattr(sys, "frozen", False) else "Quellcode",
                "Prüfung gestartet aus": _ORIGINS.get(self.data["origin"], self.data["origin"]),
                "Prozess": os.getpid(),
            },
        )
        facts = token_facts(token)
        classic = token.startswith("ghp_")
        self.step(
            "token",
            "Gespeicherter GitHub-Token",
            "failed" if classic else "ok",
            "Classic-Token: GitHub Copilot nimmt ihn nicht an." if classic else "Token vorhanden.",
            facts,
        )
        self._guard("environment", "Umgebungsvariablen dieses Windows-Kontos", self._environment)
        self._guard("windows_proxy", "Proxy-Einstellung von Windows", self._windows_proxy)
        self._guard("policy", "Copilot-Richtlinien auf diesem Gerät", self._policy)

    def _guard(self, key, title, collect):
        try:
            collect(key, title)
        except Exception as exc:  # noqa: BLE001 — a missing fact must never break the check
            self.step(key, title, "info", f"Nicht ermittelbar ({type(exc).__name__}).")

    def _environment(self, key, title):
        facts = environment_facts()
        certificates = facts["Zertifikat-Variablen"]
        status, summary = "info", "Keine Auffälligkeiten."
        if certificates != "keine":
            status = "warning"
            summary = (
                "Zertifikat-Variablen sind gesetzt. Gilt auf dem Gerät eine Copilot-Richtlinie "
                "„forceLoginOrgs“, verweigert die Copilot-Komponente deswegen die Anmeldung."
            )
        self.step(key, title, status, summary, facts)

    def _windows_proxy(self, key, title):
        settings = system_proxy._settings_or_none()
        if settings is None:
            self.step(
                key,
                title,
                "info",
                "Nicht lesbar." if sys.platform == "win32" else "Kein Windows.",
            )
            return
        if "error" in settings:
            self.step(key, title, "info", f"Nicht lesbar ({settings['error']}).")
            return
        facts = {
            "Manueller Proxy": system_proxy.redact(settings["manual_proxy"])
            if settings["manual_proxy"]
            else "aus",
            "Ausnahmen": clean(settings["bypass"], 300) or "keine",
            "Setup-Skript (PAC)": clean(settings["pac_url"], 300) or "keins",
            "Automatisch erkennen (WPAD)": "an" if settings["auto_detect"] else "aus",
        }
        if settings["pac_url"] or settings["auto_detect"]:
            proxy, how = system_proxy.script_proxy(GITHUB_API + "/", settings)
            facts["Proxy-Skript für api.github.com"] = system_proxy.redact(proxy) if proxy else how
        self.step(key, title, "info", "Gelesen wie im Browser.", facts)

    def _policy(self, key, title):
        found = policy_facts()
        restricts = any("forceloginorgs" in json.dumps(v).lower() for v in found.values())
        if not found:
            self.step(key, title, "ok", "Keine Copilot-Richtlinie auf diesem Gerät gefunden.")
            return
        self.step(
            key,
            title,
            "warning" if restricts else "info",
            "Die Firma schränkt die Copilot-Anmeldung auf bestimmte GitHub-Organisationen ein (forceLoginOrgs)."
            if restricts
            else "Copilot-Richtlinien vorhanden.",
            found,
        )

    def route(self):
        """The proxy decision MAE's checks and the runtime both use for GitHub."""
        proxy, source = system_proxy.resolve(GITHUB_API + "/")
        reachable, how = system_proxy.direct_reachable("api.github.com")
        names = {
            "env": "Umgebungsvariable",
            "system": "Windows-Proxy (manuell)",
            "pac": "Windows-Proxy-Skript (PAC/WPAD)",
            "bypass": "Proxy-Ausnahme",
            "none": "kein Proxy, direkte Verbindung",
            "local": "Lokaler Anmelde-Proxy (PX)",
        }
        self.probe_route = proxy
        facts = {"Direkte Verbindung zu api.github.com:443": how if reachable else f"nein – {how}"}
        summary = f"{names.get(source, source)}{': ' + system_proxy.redact(proxy) if proxy else ''}"
        variable = system_proxy.variable_proxy(GITHUB_API + "/")
        if variable:
            works, detail = system_proxy.proxy_reaches(variable, "api.github.com")
            facts["Proxy aus der Umgebungsvariable"] = (
                f"{system_proxy.redact(variable)}: {detail if works is not False else 'nein – ' + detail}"
            )
            if source != "env":
                summary += " (der Proxy aus der Umgebungsvariable kommt nicht durch)"
        if source == "local":
            before = system_proxy.configured_route(GITHUB_API + "/")
            _, why = system_proxy.route_works(GITHUB_API + "/", before)
            via = f": {system_proxy.redact(before[0])}" if before[0] else ""
            facts["Eingestellter Weg"] = f"{names.get(before[1], before[1])}{via}: nein – {why}"
        self.step("route", "Netzwerkweg zu GitHub", "info", summary, facts)
        return proxy

    def runtime_started(self, route, seconds):
        self.runtime_route = route or {}
        names = {
            "env": "aus der Umgebungsvariable des Windows-Kontos",
            "system": "Windows-Proxy, von MAE übergeben",
            "pac": "Windows-Proxy-Skript, von MAE übergeben",
            "local": "lokaler Anmelde-Proxy, von MAE übergeben",
        }
        proxy = self.runtime_route.get("proxy")
        self.step(
            "runtime_start",
            "Copilot-Komponente starten",
            "ok",
            f"Gestartet in {seconds:.1f} s.",
            {
                "Proxy der Komponente": f"{proxy} ({names.get(self.runtime_route.get('source'), self.runtime_route.get('source'))})"
                if proxy
                else "keiner, direkte Verbindung",
                "Von MAE ersetzt, weil er nicht durchkommt": self.runtime_route.get("replaced"),
            },
        )

    def runtime_failed(self, phase, exc, friendly):
        self.error, self.error_phase = exc, phase
        titles = {
            "runtime_start": "Copilot-Komponente starten",
            "runtime_auth": "Anmeldestatus der Copilot-Komponente",
            "models": "Modelle mit dem Token abrufen",
        }
        from app.infrastructure.diagnostics.diagnostic_errors import error_evidence

        evidence = error_evidence(exc)
        statuses = {
            node.get("fields", {}).get("status_code")
            for node in evidence.get("nodes", [])
            if node.get("fields", {}).get("status_code") is not None
        }
        # The runtime writes e.g. "Failed to fetch Copilot user info: 401 Unauthorized".
        statuses.update(
            int(code)
            for code in re.findall(r"\b([1-5][0-9]{2}) (?:[A-Z][a-z]+(?: [A-Za-z]+)*)\b", str(exc))
        )
        statuses = sorted(statuses)
        self.step(
            phase,
            titles.get(phase, phase),
            "failed",
            friendly,
            {
                "Fehlerart": type(exc).__name__
                if str(exc) or not isinstance(exc, TimeoutError)
                else "Zeitüberschreitung",
                "HTTP-Status": statuses or "keiner gemeldet",
                "Meldung der Komponente": clean(str(exc), 900, self.token) or "keine Meldung",
            },
        )

    def runtime_auth(self, status):
        self.auth = status
        if status is None:
            self.step(
                "runtime_auth",
                "Anmeldestatus der Copilot-Komponente",
                "info",
                "Nicht abrufbar (nur Diagnose).",
            )
            return
        authenticated = status.get("isAuthenticated")
        self.step(
            "runtime_auth",
            "Anmeldestatus der Copilot-Komponente",
            "ok" if authenticated else "warning",
            "Die Komponente meldet sich als angemeldet."
            if authenticated
            else "Die Komponente meldet „nicht angemeldet“. Entscheidend ist der folgende Modellabruf.",
            {
                "angemeldet": authenticated,
                "Art": status.get("authType"),
                "Server": status.get("host"),
                "Konto": status.get("login"),
                "Meldung": clean(status.get("statusMessage"), 900, self.token) or "keine",
            },
        )

    def models_ok(self, choices, catalogue_states=None):
        names = [c["id"] for c in choices]
        states = catalogue_states or {}
        self.step(
            "models",
            "Modelle mit dem Token abrufen",
            "ok" if names else "failed",
            f"{len(names)} Modelle verfügbar."
            if names
            else "Copilot liefert für diesen Zugang keine freigegebenen Modelle.",
            {
                "Modelle": ", ".join(names[:12]) + (" …" if len(names) > 12 else "")
                if names
                else "keine",
                # Before MAE drops models the organization has disabled or not configured.
                "Gemeldet von Copilot (nach Freigabestatus)": ", ".join(
                    f"{state}: {count}" for state, count in sorted(states.items())
                )
                or None,
            },
        )

    def probes_done(self, probes):
        self.probes = probes
        if probes is None:
            self.step("github", "Direkte Prüfung bei GitHub", "skipped", "Nicht ausgeführt.")
            return
        if "error" in probes:
            self.step("github", "Direkte Prüfung bei GitHub", "info", probes["error"])
            return
        reach = probes["reach"]
        via = system_proxy.redact(self.probe_route) if self.probe_route else "direkt"
        if reach["status"] is None:
            self.step(
                "github_reachable",
                "GitHub erreichbar (api.github.com)",
                "failed",
                reach["error"],
                {"Weg": via, "Dauer": f"{reach['seconds']} s", "Technisch": reach.get("technical")},
            )
            return
        if reach.get("foreign"):
            headers = reach.get("headers") or {}
            self.step(
                "github_reachable",
                "GitHub erreichbar (api.github.com)",
                "failed",
                f"Es antwortet nicht GitHub, sondern ein Filter im Netzwerk (HTTP {reach['status']}).",
                {
                    "Weg": via,
                    "Antwort von": headers.get("server") or headers.get("via") or "unbekannt",
                },
            )
            return
        if reach.get("verified") is False:
            self.step(
                "github_reachable",
                "GitHub erreichbar (api.github.com)",
                "warning",
                f"Serverfehler ohne GitHub-Kennung (HTTP {reach['status']}); ob GitHub selbst "
                "geantwortet hat, ist offen. Der Token wurde deshalb nicht direkt geprüft.",
                {"Weg": via},
            )
            return
        self.step(
            "github_reachable",
            "GitHub erreichbar (api.github.com)",
            "ok",
            f"Antwort HTTP {reach['status']} in {reach['seconds']} s.",
            {"Weg": via},
        )
        user = probes["user"]
        body = user.get("body") or {}
        headers = user.get("headers") or {}
        facts = {
            "HTTP-Status": user["status"] or user.get("error"),
            "Konto": body.get("login"),
            "Token läuft ab": headers.get("github-authentication-token-expiration")
            or "kein Datum gemeldet",
            "SSO": headers.get("x-github-sso"),
            "Meldung von GitHub": clean(body.get("message"), 300),
        }
        status = user["status"]
        summary = {
            200: "GitHub akzeptiert den Token.",
            401: "GitHub lehnt den Token ab: ungültig, abgelaufen, widerrufen oder unvollständig kopiert.",
            403: "GitHub verweigert dem Token den Zugriff.",
        }.get(status, f"Unerwartete Antwort ({status or user.get('error')}).")
        self.step(
            "github_token", "Token bei GitHub", "ok" if status == 200 else "failed", summary, facts
        )
        copilot = probes["copilot"]
        body = copilot.get("body") or {}
        endpoints = body.get("endpoints") if isinstance(body.get("endpoints"), dict) else {}
        orgs = body.get("organization_login_list")
        facts = {
            "HTTP-Status": copilot["status"] or copilot.get("error"),
            "Copilot-Tarif": body.get("copilot_plan") or body.get("access_type_sku"),
            "Chat freigeschaltet": body.get("chat_enabled"),
            "Copilot über Organisationen": ", ".join(map(str, orgs[:20]))
            if isinstance(orgs, list) and orgs
            else None,
            "Copilot-Server": clean(str(endpoints.get("api")), 200)
            if endpoints.get("api")
            else None,
            "Meldung von GitHub": clean(body.get("message"), 300),
            "Nötige Berechtigung laut GitHub": (copilot.get("headers") or {}).get(
                "x-accepted-github-permissions"
            ),
        }
        status = copilot["status"]
        ok = status == 200
        self.step(
            "copilot_access",
            "Copilot-Freigabe für diesen Token",
            "ok" if ok else "failed",
            "Copilot ist für dieses Konto und diesen Token freigeschaltet."
            if ok
            else f"Copilot gibt diesen Token nicht frei (HTTP {status or copilot.get('error')}).",
            facts,
        )

    def conclude(self, connected, friendly):
        self.data["connected"] = connected
        self.data["verdict"] = _verdict(self, connected, friendly)
        self.data["finished_after_seconds"] = round(time.monotonic() - self.started, 2)
        # The direct GitHub checks run alongside the runtime; list them in reading order.
        self.data["steps"].sort(
            key=lambda s: (
                _STEP_ORDER.index(s["key"]) if s["key"] in _STEP_ORDER else len(_STEP_ORDER)
            )
        )
        for step in self.data["steps"]:
            step["facts"] = {k: v for k, v in step["facts"].items() if v is not None}
        return self.data

    def text(self):
        return render_text(self.data)


def _policy_verdict(text):
    lowered = text.lower()
    if (
        "copilot policy" not in lowered
        and "forcelogin" not in lowered
        and "device is managed" not in lowered
    ):
        return None
    intro = (
        "Auf diesem Gerät gilt eine Copilot-Richtlinie der Firma, die die Anmeldung auf "
        "freigegebene GitHub-Organisationen beschränkt (forceLoginOrgs)."
    )
    variable = re.search(r"`([A-Za-z0-9_]+)` is set in this environment", text)
    if variable:
        name = variable.group(1)
        return (
            "policy_environment",
            (
                f"{intro} Die Copilot-Komponente verweigert die Anmeldung, weil die "
                f"Umgebungsvariable {name} gesetzt ist."
            ),
            (
                f"Die Windows-Umgebungsvariable {name} entfernen (Windows-Suche "
                "„Umgebungsvariablen“ → Benutzervariablen), MAE über „Beenden“ schließen und neu "
                "starten. Ist sie für das ganze Gerät gesetzt (Systemvariablen), die IT fragen."
            ),
        )
    if "does not belong to an approved organization" in lowered:
        return (
            "policy_org",
            f"{intro} Das GitHub-Konto dieses Tokens gehört nicht zu einer freigegebenen Organisation.",
            "Den Token mit dem GitHub-Konto erstellen, über das die Firma die Copilot-Lizenz vergibt.",
        )
    if "server-to-server" in lowered or "carries no github identity" in lowered:
        return (
            "policy_token_type",
            f"{intro} Diese Token-Art erlaubt die Richtlinie nicht.",
            COPILOT_TOKEN_HELP,
        )
    if (
        "copilot policy could not be read" in lowered
        or "rejected as invalid" in lowered
        or "empty or unusable" in lowered
        or "policy discovery failed" in lowered
    ):
        return (
            "policy_broken",
            (
                "Auf diesem Gerät ist eine Copilot-Richtlinie der Firma eingerichtet, die nicht "
                "gelesen werden kann oder ungültig ist. Solange startet Copilot hier nicht."
            ),
            "Die IT bitten, die Copilot-Richtlinie (forceLoginOrgs) auf diesem Gerät zu prüfen.",
        )
    if "memberships" in lowered or "account could not be read" in lowered:
        return (
            "policy_membership_unknown",
            (
                f"{intro} Die Copilot-Komponente konnte nicht prüfen, ob das Konto zur "
                "freigegebenen Organisation gehört."
            ),
            (
                "Die Schritte „Netzwerkweg“, „GitHub erreichbar“ und „Token bei GitHub“ prüfen; "
                "sind sie in Ordnung, die IT nach der Richtlinie fragen."
            ),
        )
    return (
        "policy",
        f"{intro} Meldung: {clean(text, 400)}",
        "Die IT nach der Copilot-Richtlinie fragen.",
    )


def _verdict(trace, connected, friendly):
    def result(category, cause, fix):
        return {"category": category, "cause": cause, "fix": fix}

    if connected:
        return result("ok", "Die Verbindung funktioniert.", "")
    token_step = trace.find("token")
    if token_step and token_step["status"] == "failed":
        return result(
            "classic_token",
            "Der gespeicherte Token ist ein klassischer Token (ghp_); GitHub Copilot nimmt ihn nicht an.",
            COPILOT_TOKEN_HELP,
        )
    probes = trace.probes or {}
    reach = probes.get("reach")
    route = (
        system_proxy.redact(trace.probe_route)
        if trace.probe_route
        else "direkte Verbindung ohne Proxy"
    )
    if reach and reach.get("status") is None:
        reason = reach.get("reason")
        if reason == "proxy_auth":
            return result(
                "proxy_auth",
                f"Der Proxy ({route}) verlangt eine Anmeldung und lässt die Verbindung zu GitHub nicht durch.",
                "Den lokalen Anmelde-Proxy PX starten (im Startmenü „RB Local Proxy Manager“) und "
                "erneut prüfen: MAE findet ein laufendes PX selbst. Sonst die IT bitten, "
                "api.github.com und *.githubcopilot.com für diesen Proxy ohne Anmeldung freizugeben.",
            )
        if reason == "certificate_verification":
            return result(
                "certificate",
                "Die Verbindung zu GitHub läuft über eine TLS-Prüfung im Firmennetz, deren Zertifikat "
                "Windows auf diesem Rechner nicht vertraut.",
                "Die IT bitten, das Firmen-Stammzertifikat im Windows-Zertifikatspeicher dieses Rechners "
                "zu installieren.",
            )
        settings_step = trace.find("windows_proxy") or {}
        uses_script = any(
            k.startswith(("Setup-Skript", "Automatisch")) and v not in ("keins", "aus")
            for k, v in settings_step.get("facts", {}).items()
        )
        hint = (
            " Windows verwendet ein Proxy-Skript; MAE konnte daraus keinen Proxy für GitHub ermitteln."
            if uses_script and not trace.probe_route
            else ""
        )
        return result(
            "network",
            f"GitHub ist von diesem Rechner aus nicht erreichbar (Weg: {route}). "
            f"{reach.get('error')}{hint}",
            "Prüfen, ob https://api.github.com im Browser dieses Rechners öffnet. Wenn ja: in Windows "
            "unter Einstellungen → Netzwerk und Internet → Proxy denselben Proxy eintragen, den der "
            "Browser nutzt, oder die IT nach der Proxy-Adresse fragen. Wenn nein: Netzwerk/VPN prüfen.",
        )
    if reach and reach.get("foreign"):
        return result(
            "network_filter",
            f"Auf dem Weg zu GitHub ({route}) beantwortet ein Filter im Firmennetz die Anfrage "
            f"selbst (HTTP {reach.get('status')}). GitHub wird nicht erreicht; am Token liegt das nicht.",
            "Die IT bitten, api.github.com und *.githubcopilot.com für dieses Windows-Konto "
            "freizugeben, und dieses Protokoll mitschicken.",
        )
    if reach and reach.get("verified") is False:
        return result(
            "github_unavailable",
            f"Auf dem Weg zu GitHub ({route}) kam ein Serverfehler (HTTP {reach.get('status')}) "
            "ohne GitHub-Kennung: GitHub oder ein Gerät im Netz davor ist gerade gestört. Der Token "
            "wurde deshalb nicht direkt geprüft.",
            "In einigen Minuten erneut prüfen und https://www.githubstatus.com ansehen. Bleibt es "
            "dabei, dieses Protokoll an die IT schicken.",
        )
    user = probes.get("user") or {}
    if user.get("status") == 401:
        return result(
            "token_rejected",
            "GitHub lehnt den Token ab: Er ist ungültig, abgelaufen, widerrufen oder unvollständig kopiert.",
            COPILOT_TOKEN_HELP,
        )
    if user.get("status") == 403:
        sso = (user.get("headers") or {}).get("x-github-sso")
        if sso:
            return result(
                "sso",
                "Die Organisation verlangt, dass der Token für ihr Single Sign-on freigegeben wird.",
                "Auf github.com → Settings → Developer settings → Personal access tokens den Token öffnen "
                "und für die Organisation „Configure SSO“ → „Authorize“ wählen.",
            )
        message = clean((user.get("body") or {}).get("message"), 300) or "ohne Begründung"
        return result(
            "token_forbidden",
            f"GitHub verweigert dem Token den Zugriff ({message}).",
            "Die Token-Einstellungen prüfen; gilt eine IP-Freigabeliste der Organisation, die IT fragen.",
        )
    copilot = probes.get("copilot") or {}
    route_info = trace.runtime_route or {}
    runtime_proxy = route_info.get("proxy") or "keiner, direkte Verbindung"
    error_text = str(trace.error).lower() if trace.error else ""
    if reach and reach.get("status") and any(hint in error_text for hint in _NETWORK_HINTS):
        # MAE itself reached GitHub over the route the runtime was given, the runtime did not.
        return result(
            "runtime_network",
            f"MAE erreicht GitHub ({route}), die Copilot-Komponente aber nicht (Proxy der "
            f"Komponente: {runtime_proxy}). Ihre Meldung: {clean(str(trace.error), 300, trace.token)}",
            "Häufige Gründe: Der Proxy verlangt eine Windows-Anmeldung (Kerberos/NTLM) oder lässt "
            "copilot-runtime.exe nicht durch, oder eine Firewall blockiert das Programm. Die IT bitten, "
            "copilot-runtime.exe aus dem MAE-Installationsordner für api.github.com und "
            "*.githubcopilot.com freizugeben, und dieses Protokoll mitschicken.",
        )
    if user.get("status") == 200 and copilot.get("status") not in (None, 200):
        message = clean((copilot.get("body") or {}).get("message"), 300)
        login = (user.get("body") or {}).get("login")
        return result(
            "copilot_not_enabled",
            f"GitHub akzeptiert den Token{' (Konto ' + login + ')' if login else ''}, aber Copilot gibt "
            f"ihn nicht frei (HTTP {copilot.get('status')}{': ' + message if message else ''}). Meist fehlt "
            "dem Token die Berechtigung „Copilot Requests“, oder das Konto hat keine Copilot-Lizenz.",
            COPILOT_TOKEN_HELP
            + " Die Copilot-Lizenz des Kontos steht unter github.com/settings/copilot; fehlt sie, die IT fragen.",
        )
    runtime_texts = " ".join(
        filter(
            None,
            [
                (trace.auth or {}).get("statusMessage") if isinstance(trace.auth, dict) else None,
                str(trace.error) if trace.error else None,
            ],
        )
    )
    policy = _policy_verdict(runtime_texts) if runtime_texts else None
    if policy:
        return result(*policy)
    phase = trace.error_phase
    if phase == "runtime_start":
        return result(
            "runtime_start",
            f"Die Copilot-Komponente startet nicht. {friendly}",
            "MAE vollständig neu installieren. Hilft das nicht, die IT fragen, ob ein Virenscanner oder "
            "AppLocker copilot-runtime.exe blockiert.",
        )
    probes_fine = user.get("status") == 200 and copilot.get("status") == 200
    if isinstance(trace.error, TimeoutError):
        return result(
            "runtime_timeout",
            "Die Copilot-Komponente hat nicht rechtzeitig geantwortet"
            + (", obwohl GitHub den Token direkt akzeptiert." if probes_fine else ".")
            + f" Proxy der Komponente: {runtime_proxy}.",
            "Erneut prüfen. Bleibt es dabei, das Protokoll an den Support schicken; meist blockiert "
            "ein Proxy oder eine Firewall den Weg der Komponente.",
        )
    if probes_fine:
        return result(
            "runtime_refused",
            "GitHub und Copilot akzeptieren den Token bei der direkten Prüfung, aber die "
            f"Copilot-Komponente scheitert: {friendly} Proxy der Komponente: {runtime_proxy}.",
            "Das Protokoll an den Support schicken; die Meldung der Komponente steht im Schritt "
            "„Modelle mit dem Token abrufen“.",
        )
    models = trace.find("models")
    if models and models["status"] == "failed" and phase is None:
        return result(
            "no_models",
            "Copilot liefert für diesen Zugang keine Modelle.",
            "Prüfen, ob das Konto eine Copilot-Lizenz hat (github.com/settings/copilot) und die "
            "Organisation Copilot CLI/SDK erlaubt; sonst die IT fragen.",
        )
    return result("unknown", friendly, "Das Protokoll an den Support schicken.")


def render_text(data):
    verdict = data.get("verdict") or {}
    lines = [
        f"MAE-Verbindungsprüfung {data.get('started_at')} · MAE {data.get('release') or 'Entwicklungsstand'}",
        "Ergebnis: " + ("VERBUNDEN" if data.get("connected") else "NICHT VERBUNDEN"),
    ]
    if not data.get("connected"):
        lines += [f"Ursache: {verdict.get('cause')}", f"Behebung: {verdict.get('fix')}"]
    lines.append("")
    for number, step in enumerate(data.get("steps", []), 1):
        label = _STATUS_LABEL.get(step["status"], step["status"])
        lines.append(f"{number:>2}. [{label}] {step['title']}: {step['summary']}")
        for key, value in step.get("facts", {}).items():
            lines.append(f"      {key}: {_shown(value)}")
    return "\n".join(lines)


def _shown(value):
    if isinstance(value, bool):
        return "ja" if value else "nein"
    if isinstance(value, dict):
        return "; ".join(f"{k}: {_shown(v)}" for k, v in value.items())
    if isinstance(value, list):
        return ", ".join(_shown(v) for v in value)
    return str(value)


def _store_path():
    from app.adapters.outbound.persistence.store import DATA_DIR

    return Path(DATA_DIR) / "diagnostics" / "connection-checks.json"


def save(data):
    path = _store_path()
    if path is None:
        return
    with _lock:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            traces = existing if isinstance(existing, list) else []
        except (OSError, ValueError):
            traces = []
        traces = [data, *traces][:MAX_TRACES]
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(traces, ensure_ascii=False, indent=1), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def recent():
    """The last connection checks, newest first, for the diagnosis export."""
    path = _store_path()
    if path is None:
        return []
    try:
        traces = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return traces if isinstance(traces, list) else []


async def finish_probes(task, timeout=45):
    try:
        return await asyncio.wait_for(task, timeout)
    except TimeoutError:
        return {
            "error": f"Die direkte Prüfung bei GitHub hat nicht innerhalb von {timeout} s geantwortet."
        }
    except Exception as exc:  # noqa: BLE001 — the probes only add evidence
        return {
            "error": f"Die direkte Prüfung bei GitHub ist fehlgeschlagen ({type(exc).__name__})."
        }


def log_trace(data):
    text = render_text(data)
    if data.get("connected"):
        _log.info("Prüfprotokoll der Copilot-Verbindung:\n%s", text)
    else:
        _log.warning("Prüfprotokoll der Copilot-Verbindung:\n%s", text)
