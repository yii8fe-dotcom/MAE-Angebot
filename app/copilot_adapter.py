"""Official GitHub Copilot SDK only; credentials never reach the browser."""

import asyncio
import hashlib
import logging
import os
import re
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Literal
from uuid import uuid4
from weakref import WeakKeyDictionary

from . import connection_trace, diagnostics, system_proxy
from .connection_trace import ConnectionTrace, clean
from .copilot_models import available_models, model_choice, session_options
from .diagnostic_errors import error_evidence
from .diagnostic_runtime import (
    capture_runtime_identity,
    runtime_environment,
    safe_version,
)
from .diagnostics import operation
from .model_transport import ModelTransport
from .prompts import SYSTEM_PROMPT, build_prompt, parse_assessment
from .release import release_version
from .store import DATA_DIR
from .system_proxy import apply_environment, runtime_proxy_environment

_runtime_clients = WeakKeyDictionary()


def _runtime_event(name, payload):
    try:
        diagnostics.runtime_event(name, payload)
    except Exception:  # noqa: BLE001, S110 — diagnostics cannot expose errors or change work
        pass


def _client_evidence(client):
    try:
        return _runtime_clients.get(client)
    except (TypeError, AttributeError):
        return None


def configured_token() -> str:
    return os.environ.get("COPILOT_GITHUB_TOKEN", "").strip()


def configured() -> bool:
    return bool(configured_token())


def credential_stamp() -> str:
    """Server-side identity of the configured token; empty when none is set."""
    token = configured_token()
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


_generation_lock = threading.Lock()
_generation = {"stamp": None, "id": ""}


def credential_generation() -> str:
    """A random id for the browser that changes with the token and reveals nothing of it."""
    stamp = credential_stamp()
    with _generation_lock:
        if stamp != _generation["stamp"]:
            _generation.update(stamp=stamp, id=uuid4().hex if stamp else "")
        return _generation["id"]


def _native_binary(path: Path) -> bool:
    """Recognize platform binaries without loading or executing them."""
    with path.open("rb") as source:
        header = source.read(64)
        if sys.platform == "win32":
            if len(header) < 64 or header[:2] != b"MZ":
                return False
            source.seek(int.from_bytes(header[60:64], "little"))
            return source.read(4) == b"PE\0\0"
        if sys.platform.startswith("linux"):
            return header.startswith(b"\x7fELF")
        if sys.platform == "darwin":
            return header[:4] in {
                b"\xfe\xed\xfa\xce",
                b"\xce\xfa\xed\xfe",
                b"\xfe\xed\xfa\xcf",
                b"\xcf\xfa\xed\xfe",
                b"\xca\xfe\xba\xbe",
                b"\xbe\xba\xfe\xca",
                b"\xca\xfe\xba\xbf",
                b"\xbf\xba\xfe\xca",
            }
    return False


def native_runtime_connection():
    """Use the SDK's Rust runtime wrapper; never a JavaScript or shell entrypoint."""
    from copilot import RuntimeConnection
    from copilot._cli_download import ensure_runtime_wrapper

    transport = os.environ.get("COPILOT_SDK_DEFAULT_CONNECTION", "").strip().casefold()
    if transport not in ("", "stdio"):
        raise ValueError(
            "MAE verwendet ausschließlich die native Copilot-Runtime über stdio; andere Transport-Overrides sind nicht zugelassen."
        )
    override = os.environ.get("COPILOT_CLI_PATH", "").strip()
    expected_name = "copilot-runtime.exe" if sys.platform == "win32" else "copilot-runtime"
    if override:
        candidate = Path(override)
        if not candidate.is_absolute() or candidate.name.casefold() != expected_name:
            raise ValueError(
                "COPILOT_CLI_PATH muss auf den nativen copilot-runtime-Wrapper zeigen. Node.js, JavaScript-, Shell- und ältere CLI-Starter sind nicht zugelassen."
            )
    else:
        # The pinned SDK verifies its release checksum when provisioning this
        # hostless Rust wrapper plus runtime.node; no Node installation is used.
        candidate = Path(ensure_runtime_wrapper())
    try:
        wrapper = candidate.resolve(strict=True)
        library = wrapper.with_name("runtime.node")
        if (
            wrapper.name.casefold() != expected_name
            or not wrapper.is_file()
            or not library.is_file()
            or not _native_binary(wrapper)
            or not _native_binary(library)
        ):
            raise ValueError(
                "Die native Copilot-Runtime ist unvollständig oder enthält keinen gültigen nativen Wrapper mit Rust-Bibliothek."
            )
    except OSError as error:
        raise ValueError(
            "Die native Copilot-Runtime wurde nicht gefunden oder kann nicht gelesen werden."
        ) from error
    return RuntimeConnection.for_stdio(path=str(wrapper))


def session_transport_options(client, model=None):
    handler = getattr(client, "_mae_model_transport", None)
    return handler.session_options(model) if handler else {}


def new_client(*, transport: Literal["auto", "websocket", "http"] = "auto"):
    from copilot import CopilotClient

    token = configured_token()
    if not token:
        raise ValueError(
            "GitHub Copilot ist noch nicht verbunden. Bitte zuerst den freigegebenen Zugang konfigurieren und die Verbindung prüfen."
        )
    directory = DATA_DIR.parent / "copilot"
    directory.mkdir(parents=True, exist_ok=True)
    connection = native_runtime_connection()
    handler = ModelTransport(transport)
    # These switches are local to the child. The native Responses dispatcher owns
    # the retry and can reconstruct conversation state for the HTTP fallback.
    connection.env = dict(os.environ if connection.env is None else connection.env)
    for key, disable in (
        ("COPILOT_CLI_DISABLE_WEBSOCKET_RESPONSES", transport == "http"),
        ("COPILOT_CLI_DISABLE_WEBSOCKET_HTTP_FALLBACK", transport == "websocket"),
    ):
        connection.env.pop(key, None)
        if disable:
            connection.env[key] = "1"
    client = CopilotClient(
        connection=connection,
        request_handler=handler,
        mode="empty",
        base_directory=str(directory),
        working_directory=str(directory),
        github_token=token,
        use_logged_in_user=False,
        log_level="none",
        enable_remote_sessions=False,
    )
    try:
        # The model list must use the token this runtime was started with, even
        # if the settings change while the client is running.
        client._mae_github_token = token
        client._mae_model_transport = handler
        client._mae_connection = connection
        configured_env = runtime_environment()
        _runtime_clients[client] = {
            "connection": connection,
            "configured_environment": configured_env,
        }
        _runtime_event(
            "runtime.environment",
            {
                "runtime_environment": {
                    "configured": configured_env,
                    "passed_to_sdk": "not_yet_started",
                    "actual_usage": "unknown",
                }
            },
        )
        _runtime_event(
            "runtime.lifecycle",
            {"runtime": {"phase": "configured", "transport": "stdio", "runtime_log_level": "none"}},
        )
        capture_runtime_identity(connection.path, _runtime_event)
    except Exception:  # noqa: BLE001, S110 — diagnostics cannot expose errors or change work
        pass
    return client


async def _observe_runtime_status(client):
    """The supported local status RPC is diagnostic-only and never holds up work."""
    with diagnostics.diagnostic_context():
        pass  # Register this inherited run context for target-owned shutdown evidence.
    try:
        status = await asyncio.wait_for(client.get_status(), timeout=1)
        protocol = getattr(status, "protocol_version", None)
        _runtime_event(
            "runtime.status",
            {
                "runtime": {
                    "observed_version": safe_version(getattr(status, "version", None)),
                    "protocol_version": protocol
                    if type(protocol) is int and 0 <= protocol <= 10000
                    else None,
                    "source": "public_status_rpc",
                }
            },
        )
    except (Exception, asyncio.CancelledError):  # noqa: BLE001 — optional local diagnostic RPC
        _runtime_event(
            "runtime.status",
            {"runtime": {"observed_version": "unknown", "source": "public_status_rpc_unavailable"}},
        )


async def _runtime_proxy(supplied):
    """The runtime reads only HTTP(S)_PROXY; give it the route MAE's own requests use."""
    try:
        added, route = await asyncio.to_thread(runtime_proxy_environment, supplied)
    except Exception as exc:  # noqa: BLE001 — without a decision the runtime keeps its own default
        return {}, {"source": "unknown", "proxy": None, "error": type(exc).__name__}
    return added, route


async def start_client(client):
    """Preserve SDK startup semantics and make the supplied child environment explicit."""
    evidence = _client_evidence(client)
    connection, previous_env, added = getattr(client, "_mae_connection", None), None, {}
    if connection is None and evidence is not None:
        connection = evidence.get("connection")
    if connection is not None:
        try:
            base = dict(os.environ if connection.env is None else connection.env)
        except Exception:  # noqa: BLE001 — an unusual connection object keeps the SDK default
            base = dict(os.environ)
        added, route = await _runtime_proxy(base)
        with suppress(Exception):
            client._mae_proxy_route = route
        logging.getLogger(__name__).info(
            "Proxy der Copilot-Komponente: %s (Quelle: %s)%s",
            route.get("proxy") or "keiner, direkte Verbindung",
            route.get("source"),
            f", ersetzt {route['replaced']}, der nicht durchkommt" if route.get("replaced") else "",
        )
    try:
        if connection is not None:
            previous_env = connection.env
            # The SDK otherwise performs this exact copy just before Popen. Stdio
            # startup has no intervening await before the process is spawned.
            supplied = apply_environment(
                dict(os.environ if previous_env is None else previous_env), added
            )
            connection.env = supplied
        if evidence is not None:
            _runtime_event(
                "runtime.environment",
                {
                    "runtime_environment": {
                        "configured": evidence["configured_environment"],
                        "passed_to_sdk": runtime_environment(supplied),
                        "source": "explicit_connection_environment",
                        "actual_usage": "unknown",
                    }
                },
            )
    except Exception:  # noqa: BLE001, S110 — preserve SDK behavior if diagnostics fail
        pass
    _runtime_event("runtime.lifecycle", {"runtime": {"phase": "start_requested"}})
    try:
        await client.start()
    except BaseException:
        _runtime_event("runtime.lifecycle", {"runtime": {"phase": "start_failed"}})
        raise
    finally:
        if connection is not None:
            with suppress(Exception):
                connection.env = previous_env
    _runtime_event("runtime.lifecycle", {"runtime": {"phase": "started"}})
    if evidence is not None and callable(getattr(client, "get_status", None)):
        with suppress(Exception):
            evidence["status_task"] = asyncio.create_task(_observe_runtime_status(client))


async def stop_client(client):
    evidence = _client_evidence(client)
    if evidence and (status_task := evidence.get("status_task")) is not None:
        diagnostics.mark_cancellation(status_task, "shutdown")
        status_task.cancel()
    _runtime_event("runtime.lifecycle", {"runtime": {"phase": "pre_cleanup"}})
    try:
        with operation("client.stop", timeout_seconds=5):
            errors = await asyncio.wait_for(client.stop(), timeout=5)
            if isinstance(errors, list):
                for error in errors:
                    if isinstance(error, BaseException):
                        with suppress(Exception):
                            diagnostics.record_failure(error, failure_origin="cleanup")
            _runtime_event(
                "runtime.lifecycle",
                {
                    "runtime": {
                        "phase": "stop_returned",
                        "stop_error_count": len(errors) if isinstance(errors, list) else 0,
                    }
                },
            )
    except (Exception, asyncio.CancelledError):  # noqa: BLE001 — cleanup must also handle SDK shutdown failures
        with suppress(Exception), operation("client.force_stop"):
            await client.force_stop()
    finally:
        if handler := getattr(client, "_mae_model_transport", None):
            with suppress(Exception):
                await handler.aclose()
        _runtime_event("runtime.lifecycle", {"runtime": {"phase": "post_cleanup"}})
        try:
            _runtime_clients.pop(client, None)
        except (TypeError, AttributeError):
            pass


def friendly_error(exc: Exception) -> str:
    if isinstance(exc, PermissionError) or isinstance(exc.__cause__, PermissionError):
        return "Windows verhindert den Zugriff auf die Copilot-Komponente. Bitte die Installation und Zugriffsrechte prüfen."
    text = str(exc).lower()
    if "native copilot-runtime" in text or "winerror 126" in text:
        return "Die Copilot-Komponente fehlt oder ist unvollständig. Bitte die Anwendung erneut vollständig installieren."
    # Network causes first: their texts contain words like "authentication" or
    # "policy" but say nothing about the GitHub access itself.
    if "proxy authentication" in text or ("proxy" in text and re.search(r"\b407\b", text)):
        return "Der Proxy des Netzwerks verlangt eine Anmeldung und hat die Verbindung zu GitHub abgewiesen. Am GitHub-Zugang liegt das nicht; bitte Proxy-Einstellungen oder IT-Freigabe prüfen."
    if any(s in text for s in ("proxy error", "proxy connection", "tunnel connection failed")):
        return "Die Verbindung zu GitHub ist am Proxy des Netzwerks gescheitert. Am GitHub-Zugang liegt das nicht; bitte Proxy-Einstellungen oder IT-Freigabe prüfen."
    if any(s in text for s in ("certificate", "unknown issuer", "unknownissuer")):
        return "Das Zertifikat der Verbindung zu GitHub wurde abgelehnt, häufig wegen einer Prüfung im Firmennetz. Am GitHub-Zugang liegt das nicht; bitte die IT nach dem Firmenzertifikat fragen."
    if re.search(r"\b429\b", text) or any(s in text for s in ("quota", "rate limit", "budget")):
        return "Das Copilot-Nutzungslimit wurde erreicht. Die bisherigen Ergebnisse sind gespeichert; bitte später fortsetzen."
    # Context-length errors usually mention tokens; check them before access errors.
    if any(
        s in text
        for s in (
            "context length",
            "context_length",
            "context window",
            "maximum context",
            "token limit",
            "too many tokens",
            "too long",
            "prompt token count",
            "exceeds the limit",
        )
    ):
        return "Der Dokumentumfang passt nicht in das gewählte Modell. Es wurden keine Inhalte stillschweigend gekürzt."
    refused = "Copilot lehnt den Zugriff ab. Bitte GitHub-Zugang, Copilot-Berechtigung und Unternehmensrichtlinien prüfen."
    if re.search(r"\b40[13]\b", text):
        return refused
    # A server error is not a refusal, even if it names the authentication service.
    if re.search(r"\b(?:http(?:/[0-9.]+)?|status(?:[ _]code)?)\s*[:=]?\s*5[0-9]{2}\b", text) or any(
        s in text
        for s in ("service unavailable", "bad gateway", "gateway timeout", "internal server error")
    ):
        return "GitHub Copilot ist gerade nicht erreichbar (Serverfehler). Am GitHub-Zugang liegt das nicht; bitte später erneut versuchen."
    # The runtime's own network errors (Rust/hyper and Windows socket wording).
    if any(
        s in text
        for s in (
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
            "econnrefused",
            "etimedout",
            "enotfound",
        )
    ):
        return "Die Verbindung zu GitHub ist auf dem Netzwerkweg gescheitert (Netzwerk, Proxy oder Firewall). Am GitHub-Zugang liegt das nicht."
    if any(
        s in text
        for s in (
            "unauthorized",
            "unauthorised",
            "forbidden",
            "invalid token",
            "bad credentials",
            "token expired",
            # Also "authenticated"/"authenticate": "Not authenticated" is a refusal too.
            "authenticat",
            "not authorized",
            "permission denied",
            "policy",
        )
    ):
        return refused
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "Copilot hat nicht rechtzeitig geantwortet. Der Prüfschritt wurde gestoppt und kann erneut gestartet werden."
    return "Die Copilot-Anfrage ist fehlgeschlagen. Bitte Verbindung und Verfügbarkeit des gewählten Modells prüfen. Die bisherigen Ergebnisse bleiben erhalten."


async def _log_runtime_auth_status(client):
    """The runtime's own view of its login, with its reason; diagnostic only."""
    try:
        status = await asyncio.wait_for(client.get_auth_status(), 5)
        message = getattr(status, "statusMessage", None)
        facts = {
            "isAuthenticated": getattr(status, "isAuthenticated", None),
            "authType": getattr(status, "authType", None),
            "host": getattr(status, "host", None),
            "login": getattr(status, "login", None),
            "statusMessage": message if isinstance(message, str) else None,
        }
        logging.getLogger(__name__).info(
            "Anmeldestatus der Copilot-Komponente (nur Diagnose, entscheidet nichts): "
            "angemeldet=%s Art=%s Server=%s Hinweis=%s",
            facts["isAuthenticated"],
            facts["authType"],
            facts["host"],
            clean(message, 300),
        )
        return facts
    except Exception:  # noqa: BLE001 — includes timeouts; never affects the check
        return None


def _log_connection_failure(exc):
    """Keep the real cause for support, sanitized: no raw message, no credential."""
    try:
        evidence = error_evidence(exc)
        # Status codes of every linked error: an SDK error can carry its HTTP
        # status only on an inner node.
        statuses = [
            node.get("fields", {}).get("status_code")
            for node in evidence.get("nodes", [])
            if node.get("fields", {}).get("status_code") is not None
        ]
        logging.getLogger(__name__).warning(
            "Copilot-Verbindungsprüfung fehlgeschlagen: Typen=%s Kategorien=%s Codes=%s Status=%s Technisch=%s",
            evidence.get("types"),
            evidence.get("categories"),
            evidence.get("codes"),
            statuses,
            evidence.get("technical_message"),
        )
    except Exception:  # noqa: BLE001, S110 — logging must never change the check's result
        pass


async def _local_trace_facts(trace, token):
    """Version, token, environment, Windows proxy, policy and route; never fails the check."""
    try:
        await asyncio.to_thread(trace.collect_local, token)
        return await asyncio.to_thread(trace.route)
    except Exception:  # noqa: BLE001 — facts only add evidence
        return None


async def check_connection(origin="browser"):
    if not configured():
        return {
            "configured": False,
            "connected": False,
            "models": [],
            "message": "Noch kein GitHub-Copilot-Zugang konfiguriert. Die Demo funktioniert ohne Anmeldung.",
        }
    token = configured_token()
    # An explicit check looks at the network as it is now, not as it was minutes ago.
    system_proxy.clear_cache()
    trace = ConnectionTrace(release_version(), origin)
    trace.token = token

    async def evidence():
        route = await _local_trace_facts(trace, token)
        return await connection_trace.github_probes(token, route)

    # While the runtime starts, MAE collects the local facts and asks GitHub itself
    # over the same route, so a failure can be pinned to network, token, Copilot
    # access or the runtime, without delaying the check.
    probes = asyncio.create_task(evidence())
    client = None
    phase = "runtime_start"
    result = None
    try:
        async with asyncio.timeout(45):
            client = new_client()
            started = time.monotonic()
            await start_client(client)
            trace.runtime_started(
                getattr(client, "_mae_proxy_route", None), time.monotonic() - started
            )
            # auth.getStatus reports the runtime's own login, which can read as
            # unauthenticated for a working token. It is recorded for support but
            # never decides; listing models with the token is the real check.
            phase = "runtime_auth"
            trace.runtime_auth(await _log_runtime_auth_status(client))
            phase = "models"
            models = await available_models(client)
            choices = [model_choice(model) for model in models.values()]
            trace.models_ok(choices, getattr(client, "_mae_catalogue_states", None))
            catalogue_available = any(m["id"] != "auto" for m in choices)
            result = {
                "configured": True,
                "connected": bool(choices),
                "models": choices,
                "catalogue_available": catalogue_available,
                "message": "GitHub Copilot ist verbunden."
                if catalogue_available
                else (
                    "GitHub Copilot ist verbunden. Dieser Zugang bietet aktuell nur Auto. Bei Copilot Student und Free ist das der reguläre Tarifumfang. Modell, Effort und Kontext werden dabei von Copilot bestimmt."
                    if choices
                    else "Copilot liefert für diesen Zugang derzeit keine verfügbaren Modelle."
                ),
            }
    except Exception as exc:  # noqa: BLE001 — public boundary sanitizes SDK errors and credentials
        _log_connection_failure(exc)
        message = friendly_error(exc)
        with suppress(Exception):
            # Also when the start itself failed, the verdict names the route the runtime got.
            trace.runtime_route = getattr(client, "_mae_proxy_route", None) or trace.runtime_route
            trace.runtime_failed(phase, exc, message)
        result = {"configured": True, "connected": False, "models": [], "message": message}
    finally:
        if client:
            await stop_client(client)
    try:
        trace.probes_done(await connection_trace.finish_probes(probes))
        data = trace.conclude(result["connected"], result["message"])
        connection_trace.log_trace(data)
        await asyncio.to_thread(connection_trace.save, data)
        result["trace"] = {**data, "text": connection_trace.render_text(data)}
    except Exception:
        logging.getLogger(__name__).exception("Prüfprotokoll konnte nicht erstellt werden")
    return result


class CopilotEvaluator:
    def __init__(self, client, model):
        self.client = client
        self.model = model

    async def evaluate(self, project, requirement_id, supplier_id):
        from copilot.generated.rpc import PermissionDecisionReject

        prompt = build_prompt(project, requirement_id, supplier_id)
        session = None
        try:
            session = await self.client.create_session(
                model=self.model,
                **session_transport_options(self.client, self.model),
                **session_options(project.run),
                available_tools=[],
                tools=[],
                mcp_servers={},
                system_message={"mode": "replace", "content": SYSTEM_PROMPT},
                on_permission_request=lambda *_: PermissionDecisionReject(
                    feedback="MAE permits no tool execution."
                ),
                infinite_sessions={"enabled": False},
                enable_session_store=False,
                enable_session_telemetry=False,
                enable_config_discovery=False,
                skip_custom_instructions=True,
                enable_skills=False,
                enable_file_hooks=False,
                enable_host_git_operations=False,
            )
            answer = await session.send_and_wait(prompt, timeout=120)
            if not answer or not getattr(answer.data, "content", None):
                raise ValueError("Copilot hat keinen auswertbaren Antworttext geliefert.")
            return parse_assessment(answer.data.content, project, supplier_id)
        except BaseException:
            if session:
                with suppress(Exception):
                    await asyncio.wait_for(session.abort(), 5)
            raise
        finally:
            if session:
                with suppress(Exception):
                    await asyncio.wait_for(session.disconnect(), 5)
