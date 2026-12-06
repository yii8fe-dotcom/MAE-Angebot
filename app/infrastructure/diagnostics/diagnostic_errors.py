"""Privacy-safe technical error evidence, independent of storage and analysis behavior.

Messages are reconstructed from a technical grammar. Unknown prose, response
bodies, SDK stack strings, URLs and rejected validation input are never copied. The
result labels exact safe messages separately from recognized fragments. Graph edges
describe observed Python relationships, not a claim that a root cause was proved.
"""

# These boundaries must tolerate arbitrary third-party exception/property behavior.
# ruff: noqa: BLE001

import asyncio
import builtins
import errno
import re
import socket
import ssl
import sys
from collections import deque
from enum import Enum
from http import HTTPStatus
from typing import get_args
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import ValidationError
from pydantic_core import ErrorType

MAX_NODES = 24
MAX_EDGES = 64
MAX_DEPTH = 8
MAX_MESSAGE_SCAN = 8192
MAX_FRAGMENTS = 12
MAX_STACK_FRAMES = 8

# Read only Pydantic's structured error descriptors, never its rendered exception
# (which includes rejected input). Locations are checked against the code-owned
# schema at each step; arbitrary extra keys and dictionary keys are not field names.
_VALIDATION_RULES = frozenset(get_args(ErrorType))
_SEMANTIC_RULES = {
    "Das gesamte Bild muss vollständig erfasst werden.": ("image_complete", "complete"),
    "Alle Bildbereiche müssen geprüft sein; unlesbare Details bleiben als Unsicherheit erhalten.": (
        "image_complete",
        "complete",
    ),
    "Leerstatus und erfasster Bildinhalt widersprechen sich.": (
        "image_blank_consistency",
        "is_blank",
    ),
    "Leerstatus und erfasster Seiteninhalt widersprechen sich.": (
        "page_blank_consistency",
        "is_blank",
    ),
    "Die ID muss dem angeforderten Vergleich entsprechen.": (
        "requested_comparison_id",
        "requirement_id|supplier_id",
    ),
    "Jede übergebene Kennung muss genau einmal bearbeitet werden.": (
        "resolution_exact_partition",
        "addressed_packet_ids|concern_resolutions",
    ),
    "Eine Auflösung benötigt Originalbelege.": (
        "resolution_evidence_required",
        "concern_resolutions.evidence",
    ),
    "Ungeklärte Gegenbelege erfordern ein offenes Urteil mit Klärung.": (
        "unresolved_concern",
        "status",
    ),
    "Die zitierte Dokument-ID liegt außerhalb des übergebenen Quellenpakets.": (
        "known_source_document",
        "evidence.document_id",
    ),
    "Die zitierte Abschnitts-ID gehört nicht zum angegebenen Dokument im Quellenpaket.": (
        "known_source_section",
        "evidence.section_id",
    ),
    "Die neue Aussage braucht mindestens einen Originalbeleg aus primary_fragment_ids. Kontext allein darf hier keine zusätzliche Aussage erzeugen; dessen eigener primärer Auftrag ist zuständig.": (
        "primary_source_anchor",
        "evidence",
    ),
    "Das Zitat ist leer oder liegt außerhalb der angegebenen Originalstelle; erforderlich ist ein zusammenhängender Text (Leerraum wird normalisiert).": (
        "nonempty_exact_source_quote",
        "evidence.quote",
    ),
    "Jede primäre Element-ID muss genau einmal zugeordnet sein.": (
        "structure_exact_partition",
        "groups.primary_ids",
    ),
    "Kontext enthält doppelte oder unbekannte Element-IDs.": (
        "structure_known_unique_context",
        "groups.context_ids",
    ),
    "Globale Kontext-IDs müssen eindeutige vorhandene Elemente bezeichnen.": (
        "structure_known_global_context",
        "global_context_ids",
    ),
    "Die Anforderungs-ID muss exakt der übergebenen Anforderung entsprechen.": (
        "requested_requirement_id",
        "requirement_id",
    ),
    "Nicht verifizierbare Quellenstelle oder Quelle außerhalb des Pakets.": (
        "citation_not_in_source_packet",
        "evidence",
    ),
    "Die Extraktion darf keine Kriterien- oder Anforderungs-IDs erfinden.": (
        "extraction_ids_must_be_empty",
        "requirements",
    ),
    "Jede Teilbedingung muss genau einmal mit der erlaubten ID geprüft werden.": (
        "condition_ids_must_match_exactly",
        "condition_results",
    ),
    "Eine Teilbedingung wurde nicht vollständig geprüft.": (
        "condition_must_be_complete",
        "condition_results",
    ),
    "Für dieses Urteil fehlt ein Angebotsbeleg aus dem Quellenpaket.": (
        "assessment_requires_offer_citation",
        "evidence",
    ),
    "Widersprüchliche Bewertung benötigt zwei unterschiedliche Angebotsbelege.": (
        "contradiction_requires_two_offer_citations",
        "evidence",
    ),
    "Teilbedingungen müssen den vollständigen Anforderungstext lückenlos bewahren.": (
        "condition_segments_must_preserve_source",
        "segments",
    ),
    "Die Zuordnung enthält eine doppelte oder nicht übergebene Kriterienkennung.": (
        "criterion_ids_must_be_unique_and_allowed",
        "matches",
    ),
    "Eine leere Zuordnung benötigt einen nachvollziehbaren Grund.": (
        "empty_mapping_requires_reason",
        "unmapped_reason",
    ),
    "Jede übergebene Aussage muss genau einmal zugeordnet werden.": (
        "claim_ids_must_match_exactly",
        "routes",
    ),
    "Aussagenzuordnung verweist auf eine fremde oder doppelte Anforderung.": (
        "requirement_ids_must_be_unique_and_allowed",
        "routes",
    ),
}
_JSON_RULES = {
    "EOF while parsing a value": "unexpected_end_value",
    "EOF while parsing an object": "unexpected_end_object",
    "EOF while parsing a list": "unexpected_end_array",
    "EOF while parsing a string": "unexpected_end_string",
    "key must be a string": "object_key_must_be_string",
    "trailing characters": "trailing_characters",
    "trailing comma": "trailing_comma",
    "expected value": "expected_value",
    "expected `,` or `}`": "expected_object_separator",
    "expected `,` or `]`": "expected_array_separator",
    "expected `:`": "expected_key_value_separator",
    "invalid escape": "invalid_escape",
    "invalid unicode code point": "invalid_unicode_code_point",
    "invalid number": "invalid_number",
    "number out of range": "number_out_of_range",
    "recursion limit exceeded": "nesting_limit_exceeded",
    "control character (\\u0000-\\u001F) found while parsing a string": "control_character",
}


def _validation_schema(response_model):
    # These classes and aliases come from application source, not a stored prompt
    # or a model response. A replay must resolve its model from that same registry.
    module = getattr(response_model, "__module__", None)
    if (
        module
        not in {
            "app.domain.evidence_models",
            "app.application.evaluation.scoring",
            "app.application.ingestion.vision_reader",
        }
        or getattr(sys.modules.get(module), getattr(response_model, "__name__", ""), None)
        is not response_model
    ):
        return None
    try:
        return response_model.model_json_schema()
    except Exception:
        return None


def _schema_location(location, root):
    current, path, removed = root, [], False
    for segment in location[:16]:
        candidates, pending = [], [current]
        for _ in range(24):
            if not pending:
                break
            node = pending.pop()
            if not isinstance(node, dict):
                continue
            reference = node.get("$ref", "")
            if reference.startswith("#/$defs/"):
                pending.append(root.get("$defs", {}).get(reference[8:]))
            pending.extend(node.get("anyOf", [])[:8])
            pending.extend(node.get("oneOf", [])[:8])
            candidates.append(node)
        selected = None
        if type(segment) is str:
            selected = next(
                (
                    n["properties"][segment]
                    for n in candidates
                    if segment in n.get("properties", {})
                ),
                None,
            )
        elif type(segment) is int and 0 <= segment <= 1_000_000:
            selected = next((n["items"] for n in candidates if "items" in n), None)
        if selected is None:
            path.append("<redacted>")
            removed = True
            break
        path.append(segment)
        current = selected
    if len(location) > 16:
        removed = True
    return path, current, removed


def safe_validation_details(error, response_model=None):
    """Bounded rule/field evidence; no input, arbitrary message, context or model text."""
    schema = _validation_schema(response_model)
    base = {
        "source": "pydantic" if isinstance(error, ValidationError) else "application_validator",
        "schema": response_model.__name__ if schema else "unavailable",
        "input": "not_requested_for_privacy",
        "context": "not_requested_for_privacy",
        "details": [],
    }
    if not isinstance(error, ValidationError):
        try:
            rule = _SEMANTIC_RULES.get(str(error))
        except Exception:
            rule = None
        base.update(error_count=1, retained_count=int(rule is not None), complete=bool(rule))
        if rule:
            base["details"] = [
                {
                    "rule": rule[0],
                    "field": rule[1],
                    "location_precision": "rule_scope_not_exact_item",
                }
            ]
        else:
            base["reason"] = "unrecognized_validator_rule_message_removed"
        return base
    count = error.error_count()
    base["error_count"] = count
    # errors() materializes all descriptors. Do not allocate an unbounded error
    # list just to retain its first few entries.
    if count > 256:
        return {
            **base,
            "retained_count": 0,
            "complete": False,
            "reason": "validation_error_count_limit",
        }
    descriptors = error.errors(include_input=False, include_context=False, include_url=False)
    removed = False
    for detail in descriptors[:32]:
        rule = detail.get("type")
        item = {"rule": rule if rule in _VALIDATION_RULES else "unknown_rule"}
        removed |= rule not in _VALIDATION_RULES
        location = detail.get("loc", ())
        path, node, hidden = _schema_location(location, schema or {})
        item["location"] = path
        item["location_redacted"] = hidden
        removed |= hidden
        constraints = {
            key: value
            for key, value in (node or {}).items()
            if key
            in {
                "minLength",
                "maxLength",
                "minItems",
                "maxItems",
                "minimum",
                "maximum",
                "exclusiveMinimum",
                "exclusiveMaximum",
                "multipleOf",
            }
            and type(value) in (int, float)
            and -1e9 <= value <= 1e9
        }
        if constraints:
            item["schema_constraints"] = constraints
        if rule == "json_invalid":
            # Only complete fixed parser messages plus bounded coordinates match.
            # Unknown parser prose (potentially containing data) is never copied.
            match = re.fullmatch(
                r"Invalid JSON: (.{1,128}) at line ([0-9]{1,7}) column ([0-9]{1,7})",
                detail.get("msg", ""),
            )
            if match and match[1] in _JSON_RULES:
                item.update(
                    json_rule=_JSON_RULES[match[1]], line=int(match[2]), column=int(match[3])
                )
            else:
                item["json_rule"] = "unrecognized_parser_detail_removed"
                removed = True
        base["details"].append(item)
    return {
        **base,
        "retained_count": len(base["details"]),
        "complete": count <= 32 and not removed,
        "omitted_count": max(0, count - 32),
    }


def attach_validation_details(error, response_model=None):
    """Attach only sanitized metadata at the validation boundary, before wrapping."""
    details = safe_validation_details(error, response_model)
    try:
        error._mae_validation_details = details
    except Exception:
        return details
    return details


# Accept compositions of technical terms, not arbitrary identifier-shaped strings:
# a token or a document value can itself look like an exception name/error code.
_TECHNICAL_WORDS = {
    "api",
    "capi",
    "sdk",
    "rpc",
    "json",
    "http",
    "https",
    "http1",
    "http2",
    "http3",
    "h2",
    "quic",
    "tcp",
    "udp",
    "tls",
    "ssl",
    "dns",
    "io",
    "os",
    "reqwest",
    "hyper",
    "hyper_util",
    "rustls",
    "openssl",
    "schannel",
    "undici",
    "socket",
    "websocket",
    "web",
    "error",
    "err",
    "exception",
    "failure",
    "failed",
    "invalid",
    "unsupported",
    "unavailable",
    "unexpected",
    "request",
    "response",
    "send",
    "sending",
    "receive",
    "receiving",
    "read",
    "reading",
    "write",
    "writing",
    "connect",
    "connection",
    "connected",
    "connecting",
    "disconnected",
    "disconnect",
    "reset",
    "refused",
    "aborted",
    "abort",
    "timeout",
    "timed",
    "out",
    "deadline",
    "elapsed",
    "exceeded",
    "expired",
    "expiration",
    "idle",
    "overall",
    "total",
    "stream",
    "streaming",
    "body",
    "header",
    "headers",
    "eof",
    "end",
    "closed",
    "close",
    "notify",
    "closing",
    "premature",
    "incomplete",
    "certificate",
    "cert",
    "peer",
    "verify",
    "verification",
    "issuer",
    "root",
    "signature",
    "algorithm",
    "handshake",
    "proxy",
    "tunnel",
    "authentication",
    "authorization",
    "permission",
    "denied",
    "network",
    "host",
    "unreachable",
    "transport",
    "protocol",
    "dispatch",
    "retry",
    "retries",
    "attempt",
    "attempts",
    "backoff",
    "exhausted",
    "limit",
    "rate",
    "quota",
    "server",
    "client",
    "internal",
    "external",
    "model",
    "call",
    "calls",
    "fetch",
    "get",
    "cancelled",
    "canceled",
    "cancel",
    "cancellation",
    "broken",
    "pipe",
    "name",
    "resolution",
    "lookup",
    "temporary",
    "resolving",
    "resolve",
    "decode",
    "decoding",
    "encode",
    "encoding",
    "malformed",
    "parse",
    "parsing",
    "framing",
    "frame",
    "overflow",
    "buffer",
    "flow",
    "control",
    "compression",
    "decryption",
    "decrypt",
    "alert",
    "fatal",
    "session",
    "resource",
    "busy",
    "pool",
    "legacy",
    "builder",
    "kind",
    "source",
    "cause",
    "causes",
    "chain",
    "context",
    "nested",
    "details",
    "detail",
    "duration",
    "after",
    "before",
    "during",
    "waiting",
    "wait",
    "for",
    "from",
    "by",
    "on",
    "in",
    "of",
    "to",
    "is",
    "was",
    "the",
    "a",
    "an",
    "and",
    "or",
    "not",
    "no",
    "has",
    "have",
    "been",
    "with",
    "without",
    "due",
    "because",
    "while",
    "at",
    "seconds",
    "second",
    "ms",
    "s",
    "requesterror",
    "protocolerror",
    "networkerror",
    "timeouterror",
    "connecterror",
    "readerror",
    "writeerror",
    "fetcherror",
    "unknown",
    "bad",
    "badgateway",
    "gateway",
    "service",
    "overload",
    "overloaded",
    "capacity",
    "reseterror",
    "unexpectedendofinput",
    "shutdown",
    "shutdownerror",
    "retryable",
    "nonretryable",
}


def safe_technical_identifier(value):
    """Keep new technical type/code compositions without admitting arbitrary secrets."""
    if type(value) is not str or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.:-]{0,95}", value):
        return None
    parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[0-9]+", value)
    if not parts or any(
        part.lower() not in _TECHNICAL_WORDS and part not in {"1", "2", "3"} for part in parts
    ):
        return None
    return value


def _field_state(value, kept=False, *, partial=False, unavailable=False, excluded=False):
    if unavailable:
        return "source_unavailable"
    if value is None:
        return "not_provided"
    if excluded:
        return "not_captured"
    return "partially_preserved" if partial else "preserved" if kept else "removed_for_privacy"


def _inspect_field(value, name, wire=None):
    """Inspect only a named schema field; never serialize the containing object."""
    try:
        if isinstance(value, dict):
            result = value.get(name, value.get(wire) if wire else None)
        else:
            result = getattr(value, name, None)
        return _enum_value(result), False
    except Exception:
        return None, True


# These fixed published names identify observed text, not the runtime's TLS backend.
# Payloads of Context variants can contain hostnames and are never retained.
# https://docs.rs/rustls/latest/rustls/enum.CertificateError.html
_RUSTLS_CERTIFICATE_ERRORS = {
    "BadEncoding",
    "Expired",
    "ExpiredContext",
    "NotValidYet",
    "NotValidYetContext",
    "Revoked",
    "UnhandledCriticalExtension",
    "UnknownIssuer",
    "UnknownRevocationStatus",
    "ExpiredRevocationList",
    "ExpiredRevocationListContext",
    "BadSignature",
    "UnsupportedSignatureAlgorithm",
    "UnsupportedSignatureAlgorithmContext",
    "UnsupportedSignatureAlgorithmForPublicKeyContext",
    "NotValidForName",
    "NotValidForNameContext",
    "InvalidPurpose",
    "InvalidPurposeContext",
    "InvalidOcspResponse",
    "ApplicationVerificationFailure",
}
# https://learn.microsoft.com/en-us/windows/win32/secauthn/schannel-error-codes-for-tls-and-ssl-alerts
_SCHANNEL_CODES = {
    0x80090322: "SEC_E_WRONG_PRINCIPAL",
    0x80090325: "SEC_E_UNTRUSTED_ROOT",
    0x80090326: "SEC_E_ILLEGAL_MESSAGE",
    0x80090327: "SEC_E_CERT_UNKNOWN",
    0x80090328: "SEC_E_CERT_EXPIRED",
    0x80090330: "SEC_E_DECRYPT_FAILURE",
    0x80090331: "SEC_E_ALGORITHM_MISMATCH",
    0x80092010: "CRYPT_E_REVOKED",
}

_CODE_CATEGORIES = {
    "ECONNRESET": "connection_reset",
    "ECONNABORTED": "connection_aborted",
    "ECONNREFUSED": "connection_refused",
    "ETIMEDOUT": "timeout",
    "EPIPE": "connection_reset",
    "ENETUNREACH": "network_unreachable",
    "EHOSTUNREACH": "network_unreachable",
    "EAI_AGAIN": "dns",
    "ENOTFOUND": "dns",
    "CERT_HAS_EXPIRED": "tls",
    "CERT_NOT_YET_VALID": "tls",
    "CERTIFICATE_VERIFY_FAILED": "tls",
    "DEPTH_ZERO_SELF_SIGNED_CERT": "tls",
    "SELF_SIGNED_CERT_IN_CHAIN": "tls",
    "UNABLE_TO_VERIFY_LEAF_SIGNATURE": "tls",
    "UNABLE_TO_GET_ISSUER_CERT_LOCALLY": "tls",
    "ERR_TLS_CERT_ALTNAME_INVALID": "tls",
    "ERR_SSL_PROTOCOL_ERROR": "tls",
    "ERR_PROXY_CONNECTION_FAILED": "proxy",
    "ERR_TUNNEL_CONNECTION_FAILED": "proxy",
    "ERR_NETWORK_CHANGED": "connection_interrupted",
    "ERR_CONNECTION_CLOSED": "connection_interrupted",
    "ERR_CONNECTION_RESET": "connection_reset",
    "ERR_CONNECTION_TIMED_OUT": "timeout",
    "ERR_HTTP2_PROTOCOL_ERROR": "protocol",
    "ERR_STREAM_PREMATURE_CLOSE": "connection_interrupted",
    "UND_ERR_SOCKET": "connection_interrupted",
    "UND_ERR_CONNECT_TIMEOUT": "timeout",
    "UND_ERR_HEADERS_TIMEOUT": "timeout",
    "UND_ERR_BODY_TIMEOUT": "timeout",
    "UND_ERR_CLOSED": "connection_interrupted",
    "UND_ERR_DESTROYED": "connection_interrupted",
    "ERR_TLS_HANDSHAKE_TIMEOUT": "tls",
    "EPROTO": "protocol",
}
_CODE_CATEGORIES.update({name: "tls" for name in _SCHANNEL_CODES.values()})
_PROVIDER_CODES = {
    "rate_limit_exceeded": "rate_limit",
    "insufficient_quota": "quota",
    "quota_exceeded": "quota",
    "context_length_exceeded": "context_limit",
    "model_not_found": "model_unavailable",
    "invalid_api_key": "auth",
    "authentication_error": "auth",
    "permission_denied": "auth",
    "content_filter": "content_filter",
    "server_error": "upstream",
    "invalid_request_error": "request_invalid",
}
_SDK_ERROR_TYPES = {
    "provider_error": None,
    "api_error": None,
    "network_error": "connection_interrupted",
    "timeout": "timeout",
    "timeout_error": "timeout",
    "authentication_error": "auth",
    "authorization_error": "auth",
    "permission_error": "auth",
    "rate_limit": "rate_limit",
    "rate_limit_error": "rate_limit",
    "quota_exceeded": "quota",
    "model_error": None,
    "model_call_error": None,
    "internal_error": None,
    "session_error": None,
    "agent_error": None,
    "validation_error": "validation",
    "invalid_request": "request_invalid",
}
_REMEDIATIONS = {
    "sign_in",
    "switch_account",
    "show_account",
    "review_sandbox_policy",
    "allow_sandbox_outbound",
}
_WINDOWS_CODES = {
    10013: "permission",
    10051: "network_unreachable",
    10053: "connection_aborted",
    10054: "connection_reset",
    10060: "timeout",
    10061: "connection_refused",
    10065: "network_unreachable",
    11001: "dns",
    11002: "dns",
}
_POSIX_CODES = {
    errno.ECONNRESET: "connection_reset",
    errno.ECONNABORTED: "connection_aborted",
    errno.ECONNREFUSED: "connection_refused",
    errno.ETIMEDOUT: "timeout",
    errno.EPIPE: "connection_reset",
    errno.ENETUNREACH: "network_unreachable",
    errno.EHOSTUNREACH: "network_unreachable",
}
_PUBLIC_HOSTS = {
    "github.com",
    "api.github.com",
    "api.githubcopilot.com",
    "api.individual.githubcopilot.com",
    "api.business.githubcopilot.com",
    "api.enterprise.githubcopilot.com",
    "copilot-proxy.githubusercontent.com",
}
_ID_PATTERN = r"(?:(?:req_|call_)?(?:[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}|[a-f0-9]{16,64})|(?:[a-f0-9]{4,16}:){1,4}[a-f0-9]{4,16})"
_REQUEST_ID = re.compile(_ID_PATTERN + r"\Z", re.IGNORECASE)
_MESSAGE_REQUEST_ID = re.compile(
    r"\b(?:request[-_ ]?id|x-request-id|service[-_ ]request[-_ ]id)\s*[:=]\s*[\"']?("
    + _ID_PATTERN
    + r")(?![a-z0-9_:-])",
    re.IGNORECASE,
)
_CODES = re.compile(r"\b(?:" + "|".join(sorted(_CODE_CATEGORIES)) + r")\b")
_SAFE_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,95}\Z")
_KNOWN_TYPES = {
    name
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, BaseException)
} | {
    "CancelledError",
    "InvalidStateError",
    "IncompleteReadError",
    "LimitOverrunError",
    "gaierror",
    "herror",
    "SSLError",
    "SSLCertVerificationError",
    "SSLZeroReturnError",
    "SSLWantReadError",
    "SSLWantWriteError",
    "SSLSyscallError",
    "SSLEOFError",
    "ValidationError",
    "JsonRpcError",
    "ProcessExitedError",
    "StopError",
    "CanvasError",
    "HTTPError",
    "HTTPStatusError",
    "RequestError",
    "TransportError",
    "TimeoutException",
    "ConnectTimeout",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "ConnectError",
    "ReadError",
    "WriteError",
    "CloseError",
    "ProtocolError",
    "LocalProtocolError",
    "RemoteProtocolError",
    "ProxyError",
    "UnsupportedProtocol",
    "TooManyRedirects",
    "ProviderTaskError",
    "TaskValidationError",
    "IncompleteTaskError",
    "IncompletePoolError",
    "StaleTaskError",
    "BudgetExceededError",
    "PauseRequested",
    "ChatError",
}
_VALIDATION_TYPES = {"ValidationError", "TaskValidationError", "JSONDecodeError"}
_TRUSTED_MODULES = {
    "builtins",
    "socket",
    "ssl",
    "contextlib",
    "asyncio.exceptions",
    "asyncio.tasks",
    "asyncio.timeouts",
    "asyncio.events",
    "asyncio.base_events",
    "asyncio.taskgroups",
    "copilot.session",
    "copilot.client",
    "copilot._jsonrpc",
    "copilot._stdio",
    "copilot.generated.session_events",
    "httpx._exceptions",
    "httpcore._exceptions",
    "pydantic.error_wrappers",
    "pydantic_core._pydantic_core",
    "json.decoder",
    "app.application.workflow.engine",
    "app.application.ingestion.vision_reader",
    "app.application.analysis.tasks.structured_tasks",
    "app.application.analysis.tasks.task_prompts",
    "app.application.analysis.tasks.task_failures",
    "app.infrastructure.work_pool",
    "app.application.ingestion.preprocessing",
    "app.adapters.outbound.copilot.copilot_adapter",
    "app.infrastructure.budgeting",
    "app.application.chat.chat",
    "app.adapters.outbound.documents.extractor_adapter",
    "app.infrastructure.diagnostics.diagnostics",
    "app.infrastructure.diagnostics.diagnostic_errors",
}
_PHRASES = {
    "connection reset by peer": "connection_reset",
    "connection reset": "connection_reset",
    "broken pipe": "connection_reset",
    "connection refused": "connection_refused",
    "socket hang up": "connection_interrupted",
    "peer closed connection without sending TLS close_notify": "abrupt_tls_close",
    "fetch failed": "connection_interrupted",
    "getaddrinfo failed": "dns",
    "temporary failure in name resolution": "dns",
    "name or service not known": "dns",
    "certificate verify failed": "tls",
    "unable to get local issuer certificate": "tls",
    "self signed certificate": "tls",
    "certificate has expired": "tls",
    "unable to verify first certificate": "tls",
    "hostname mismatch": "tls",
    "tls handshake failed": "tls",
    "handshake failure": "tls",
    "unauthorized": "auth",
    "authentication failed": "auth",
    "token expired": "auth",
    "proxy authentication required": "proxy_auth",
    "proxy connection failed": "proxy",
    "rate limit exceeded": "rate_limit",
    "context length exceeded": "context_limit",
    "quota exceeded": "quota",
    "insufficient quota": "quota",
    "socket timed out": "timeout",
    "request timed out": "timeout",
    "connection timed out": "timeout",
    "connection closed": "connection_interrupted",
    "stdio pipe closed": "runtime_exit",
    "runtime process exited": "runtime_exit",
    "runtime process terminated": "runtime_exit",
    "copilot process exited unexpectedly": "runtime_exit",
    "cli process exited": "runtime_exit",
    "stream terminated": "connection_interrupted",
    "stream disconnected": "connection_interrupted",
    "unexpected eof": "connection_interrupted",
    "connection terminated": "connection_interrupted",
    "wrong version number": "tls",
    "invalid peer certificate": "tls",
    "certificate not valid for name": "tls",
    "certificate expired": "tls",
    "certificate not valid yet": "tls",
    "certificate revocation list expired": "tls",
    "client error (Connect)": "connect",
    "error sending request": "request_error",
    "tls handshake eof": "tls",
    "tls handshake timeout": "tls",
    "tls handshake timed out": "tls",
    "unexpected eof during tls handshake": "tls",
    "operation timed out": "timeout",
    "deadline has elapsed": "timeout",
    "deadline exceeded": "timeout",
    "read timeout": "timeout",
    "connect timeout": "timeout",
    "idle timeout": "timeout",
    "error trying to connect": "connect",
    "tcp connect error": "connect",
    "dns error": "dns",
    "error decoding response body": "protocol",
    "error reading a body from connection": "connection_interrupted",
    "connection closed before message completed": "connection_interrupted",
    "stream error received": "protocol",
    "http2 error": "protocol",
    "retry attempts exhausted": "retry_exhausted",
    "retry limit exceeded": "retry_exhausted",
}


def _get(value, name, issues=None):
    try:
        return value.get(name) if isinstance(value, dict) else getattr(value, name, None)
    except Exception:
        if issues is not None:
            issues.add("field_unavailable")
        return None


def _enum_value(value):
    return value.value if isinstance(value, Enum) else value


def _status_category(value):
    return {
        401: "auth",
        403: "auth",
        407: "proxy_auth",
        429: "rate_limit",
        502: "upstream_502",
        503: "upstream_503",
        504: "upstream_504",
    }.get(value, "upstream" if 500 <= value <= 599 else "request_invalid" if value >= 400 else None)


def _safe_id(value):
    return value if type(value) is str and _REQUEST_ID.fullmatch(value) else None


def _known_code(value):
    if type(value) is not str:
        return None
    if value in _CODE_CATEGORIES or value in _PROVIDER_CODES:
        return value
    if re.fullmatch(r"0[xX][0-9a-fA-F]{8}", value):
        return _SCHANNEL_CODES.get(int(value, 16))
    return safe_technical_identifier(value)


def _opaque_id(value):
    try:
        return str(UUID(value)) if type(value) is str else None
    except (ValueError, AttributeError):
        return None


def _endpoint(value):
    if type(value) is not str:
        return None
    try:
        url = urlsplit(value[:2048])
        result = {"redacted": True}
        if url.scheme in ("http", "https"):
            result["protocol"] = url.scheme
        if url.hostname in _PUBLIC_HOSTS and url.username is None and url.password is None:
            result["service_host"] = url.hostname
        return result
    except ValueError:
        return {"redacted": True}


def _message_data(value, *, validation=False):
    present = type(value) is str and bool(value)
    omitted = {
        "text": None,
        "mode": "omitted",
        "redacted": present,
        "truncated": False,
        "fragments": [],
    }
    if not present or validation:
        return omitted, [], [], {}
    text = value[:MAX_MESSAGE_SCAN]
    fragments, signals, codes, fields = [], [], [], {}
    occupied = []
    fragments_omitted = False

    def add(kind, output, span, category=None, **numbers):
        nonlocal fragments_omitted
        if any(span[0] >= start and span[1] <= end for start, end in occupied):
            return False
        if len(fragments) >= MAX_FRAGMENTS:
            fragments_omitted = True
            return False
        occupied.append(span)
        fragments.append({"kind": kind, "text": output, **numbers})
        if category:
            signals.append({"category": category, "basis": "message_fragment." + kind})
        return True

    # Preserve a runtime-reported retry summary, never infer attempts/backoff from
    # event timings. Only the fixed terminal-wrapper grammar admits these numbers.
    retry_summary = re.search(
        r"\bFailed to get response from (?:the )?(?:AI )?model\s*;\s*"
        r"retried ([0-9]{1,3}) times?\s*\(\s*total retry wait(?: time)?\s*[:=]?\s*"
        r"([0-9]{1,5}(?:\.[0-9]{1,6})?) seconds?\s*\)",
        text,
        re.IGNORECASE,
    )
    if retry_summary:
        retries, wait_seconds = int(retry_summary.group(1)), float(retry_summary.group(2))
        if wait_seconds <= 86400 and add(
            "runtime_retry_summary",
            f"Failed to get response from the model; retried {retries} times "
            f"(total retry wait time: {wait_seconds:g} seconds)",
            retry_summary.span(),
            "retry_exhausted",
            reported_retry_count=retries,
            reported_wait_seconds=wait_seconds,
            measurement="runtime_reported_not_independently_observed",
        ):
            fields["runtime_retry_summary"] = {
                "reported_retry_count": retries,
                "reported_wait_seconds": wait_seconds,
                "source": "runtime_error_message",
                "measurement": "runtime_reported_not_independently_observed",
                "network_attempt_count": None,
            }
    for match in re.finditer(
        r"\bTimeout after ([0-9]{1,6}(?:\.[0-9]{1,6})?)s waiting for session\.idle\b",
        text,
        re.IGNORECASE,
    ):
        seconds = float(match.group(1))
        if seconds <= 86400 and add(
            "application_timeout",
            f"Timeout after {match.group(1)}s waiting for session.idle",
            match.span(),
            "application_timeout",
            timeout_seconds=seconds,
        ):
            signals.append({"category": "timeout", "basis": "message_fragment.application_timeout"})
    for match in re.finditer(
        r"\b(?:CLI|Copilot|runtime) process exited with code (-?[0-9]{1,10})\b",
        text,
        re.IGNORECASE,
    ):
        exit_code = int(match.group(1))
        if -(2**31) <= exit_code < 2**32:
            add(
                "runtime_exit",
                f"CLI process exited with code {exit_code}",
                match.span(),
                "runtime_exit",
                exit_code=exit_code,
            )
            fields.setdefault("exit_code", exit_code)
    for match in re.finditer(
        r"\b(?:HTTP(?:/[12](?:\.\d)?)?|status(?:[_ ]code)?)\s*[:=]?\s*([1-5][0-9]{2})\b",
        text,
        re.IGNORECASE,
    ):
        status = int(match.group(1))
        try:
            phrase = " " + HTTPStatus(status).phrase
        except ValueError:
            phrase = ""
        add(
            "http_status",
            f"HTTP {status}{phrase}",
            match.span(),
            _status_category(status),
            status_code=status,
        )
        fields.setdefault("status_code", status)
    for match in _CODES.finditer(text):
        code = match.group(0)
        add("transport_code", code, match.span(), _CODE_CATEGORIES[code])
        codes.append(code)
    certificate_pattern = (
        r"\b(?:invalid peer certificate\s*:\s*|InvalidCertificate\(\s*|CertificateError::)("
        + "|".join(sorted(_RUSTLS_CERTIFICATE_ERRORS, key=len, reverse=True))
        + r")(?![A-Za-z0-9_])"
    )
    for match in re.finditer(certificate_pattern, text):
        code = match.group(1)
        add(
            "rustls_certificate",
            f"invalid peer certificate: {code}",
            match.span(),
            "tls",
            certificate_error=code,
        )
        codes.append(code)
        fields.setdefault("rustls_certificate_error", code)
    for match in re.finditer(r"(?<![A-Za-z0-9_])0[xX][0-9a-fA-F]{8}(?![A-Za-z0-9_])", text):
        number = int(match.group(0), 16)
        if number in _SCHANNEL_CODES:
            code = _SCHANNEL_CODES[number]
            canonical = f"0x{number:08x}"
            add("schannel_status", f"{code} ({canonical})", match.span(), "tls", hresult=canonical)
            codes.extend((code, canonical))
            fields.setdefault("schannel_hresult", canonical)
    for match in re.finditer(
        r"\b(?:WinError|os error)\s*[:=\[ (]*\s*([0-9]{1,5})\b", text, re.IGNORECASE
    ):
        code = int(match.group(1))
        if code in _WINDOWS_CODES:
            add(
                "windows_error",
                f"WinError {code}",
                match.span(),
                _WINDOWS_CODES[code],
                winerror=code,
            )
            fields.setdefault("winerror", code)
    for match in re.finditer(r"\bJSON-RPC Error\s+(-?[0-9]{1,6})\b", text, re.IGNORECASE):
        code = int(match.group(1))
        add("rpc_error", f"JSON-RPC Error {code}", match.span(), "rpc", rpc_code=code)
        fields.setdefault("rpc_code", code)
    for match in re.finditer(r"\b[A-Za-z][A-Za-z0-9_:.-]*(?:Error|Exception)\b", text):
        identifier = safe_technical_identifier(match.group(0))
        if identifier:
            add("technical_type", identifier, match.span())
    for phrase, category in _PHRASES.items():
        match = re.search(
            r"(?<![A-Za-z0-9_])" + re.escape(phrase) + r"(?![A-Za-z0-9_])", text, re.IGNORECASE
        )
        if match:
            add("technical_phrase", phrase, match.span(), category)
    request = _MESSAGE_REQUEST_ID.search(text)
    if request:
        fields["request_id"] = request.group(1)
    for candidate in re.findall(r"https?://[^\s\"'<>]+", text):
        endpoint = _endpoint(candidate)
        if endpoint and endpoint.get("service_host"):
            fields["service_host"] = endpoint["service_host"]
            break
    truncated = len(value) > MAX_MESSAGE_SCAN or fragments_omitted
    fragments = fragments[:MAX_FRAGMENTS]
    rendered = "; ".join(fragment["text"] for fragment in fragments) or None
    exact = rendered is not None and value.strip() == rendered
    return (
        {
            "text": rendered,
            "mode": "exact" if exact else "recognized_fragments" if rendered else "omitted",
            "redacted": not exact,
            "truncated": truncated,
            "fragments": fragments,
            "context": _technical_context(text) if fragments else None,
        },
        signals,
        sorted(set(codes)),
        fields,
    )


def _technical_context(text):
    """Retain ordered technical syntax/causes while replacing every unknown token.

    This deliberately does not rely on detecting only known secret prefixes. URLs,
    paths and quotes are removed before tokenization. No arbitrary prose survives.
    The fragment view remains for backwards-compatible classifications.
    """
    text = re.sub(
        r"\b(?:authorization|password|token|api_key)\s*[:=]\s*(?:Bearer\s+)?[^\s]+",
        " [redacted] ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"https?://[^\s<>]+|[A-Za-z]:[\\/][^\s]+|/[^\s]+", " [redacted] ", text)
    text = re.sub(r"\"[^\"]*\"|'[^']*'", " [redacted] ", text)
    output = []
    for token in re.findall(r"[A-Za-z][A-Za-z0-9_.:-]*|[0-9]+|[(){}\[\],;:=]", text)[:256]:
        if (
            token.lower() in _TECHNICAL_WORDS
            or safe_technical_identifier(token)
            or re.fullmatch(r"[(){}\[\],;:=]", token)
        ):
            output.append(token)
        elif not output or output[-1] != "[redacted]":
            output.append("[redacted]")
    return " ".join(output)[:1536] or None


def technical_message(value, *, validation=False):
    """A finite safe technical reconstruction, explicitly marked as exact or partial."""
    try:
        return _message_data(value, validation=validation)[0]
    except Exception:
        return {
            "text": None,
            "mode": "omitted",
            "redacted": True,
            "truncated": False,
            "fragments": [],
            "extraction_incomplete": True,
        }


def _source(error):
    module = type(error).__module__
    if module == "builtins" or module in ("asyncio.exceptions", "socket", "ssl"):
        return {"kind": "python_exception", "origin": "python", "module": module}
    for prefix, origin in (
        ("copilot", "copilot_sdk"),
        ("app", "application"),
        ("httpx", "transport_library"),
        ("httpcore", "transport_library"),
        ("pydantic", "validation_library"),
        ("pydantic_core", "validation_library"),
    ):
        if module == prefix or module.startswith(prefix + "."):
            result = {"kind": "python_exception", "origin": origin}
            if module in _TRUSTED_MODULES:
                result["module"] = module
            return result
    return {"kind": "python_exception", "origin": "other"}


def _stack(error):
    result = []
    tb = error.__traceback__
    traversed = 0
    while tb is not None and traversed < 128:
        frame = tb.tb_frame
        module = frame.f_globals.get("__name__", "")
        trusted = type(module) is str and module in _TRUSTED_MODULES
        name = frame.f_code.co_name
        result.append(
            {
                "file": module.rsplit(".", 1)[-1] + ".py" if trusted else "external",
                "line": tb.tb_lineno,
                "function": name if trusted and _SAFE_IDENTIFIER.fullmatch(name) else "redacted",
            }
        )
        tb = tb.tb_next
        traversed += 1
    return result[-MAX_STACK_FRAMES:]


def _type_signals(error, name):
    result = []
    for kind, category in (
        (TimeoutError, "timeout"),
        (asyncio.CancelledError, "cancelled"),
        (ConnectionResetError, "connection_reset"),
        (BrokenPipeError, "connection_reset"),
        (ConnectionAbortedError, "connection_aborted"),
        (ConnectionRefusedError, "connection_refused"),
        (socket.gaierror, "dns"),
        (socket.herror, "dns"),
        (ssl.SSLError, "tls"),
        (PermissionError, "permission"),
        (FileNotFoundError, "local_io"),
    ):
        if isinstance(error, kind):
            result.append({"category": category, "basis": "exception_type"})
    category = {
        "ValidationError": "validation",
        "TaskValidationError": "validation",
        "JSONDecodeError": "validation",
        "IncompleteTaskError": "incomplete_output",
        "StaleTaskError": "stale_state",
        "BudgetExceededError": "local_budget",
        "ProcessExitedError": "runtime_exit",
        "JsonRpcError": "rpc",
        "PauseRequested": "paused",
        "ConnectTimeout": "timeout",
        "ReadTimeout": "timeout",
        "WriteTimeout": "timeout",
        "PoolTimeout": "timeout",
        "ProxyError": "proxy",
    }.get(name)
    if category:
        result.append({"category": category, "basis": "exception_type"})
    return result


def _numeric_fields(value, signals, issues):
    fields = {}
    for name in (
        "errno",
        "winerror",
        "status_code",
        "exit_code",
        "returncode",
        "verify_code",
        "code",
        "hresult",
    ):
        number = _get(value, name, issues)
        if type(number) is not int or not -(2**31) <= number < 2**32:
            continue
        if name == "status_code" and not 100 <= number <= 599:
            continue
        fields[name] = number
        category = None
        if name == "status_code":
            category = _status_category(number)
        elif name in ("errno", "winerror"):
            category = _WINDOWS_CODES.get(number)
            if category is None and name == "errno":
                category = _POSIX_CODES.get(number)
        elif name == "verify_code":
            category = "tls"
        if name in ("winerror", "code", "hresult") and (number & 0xFFFFFFFF) in _SCHANNEL_CODES:
            unsigned = number & 0xFFFFFFFF
            fields["schannel_hresult"] = f"0x{unsigned:08x}"
            fields["schannel_status"] = _SCHANNEL_CODES[unsigned]
            category = "tls"
        if category:
            signals.append({"category": category, "basis": "structured." + name})
    return fields


def _exception_node(error, identifier):
    issues = set()
    original_name = type(error).__name__
    name = (
        original_name
        if original_name in _KNOWN_TYPES
        else safe_technical_identifier(original_name) or "Exception"
    )
    validation_details = getattr(error, "_mae_validation_details", None)
    if validation_details is None and isinstance(error, ValidationError):
        validation_details = safe_validation_details(error)
    validation = original_name in _VALIDATION_TYPES or validation_details is not None
    try:
        message = "" if validation or isinstance(error, BaseExceptionGroup) else str(error)
    except Exception:
        message = ""
        issues.add("message_unavailable")
    presentation, signals, codes, message_fields = _message_data(message, validation=validation)
    if validation:
        presentation["redacted"] = True
        presentation["reason"] = (
            "validation_details_sanitized"
            if validation_details
            else "validation_input_not_inspected"
        )
    signals.extend(_type_signals(error, original_name))
    if validation_details is not None:
        signals.append({"category": "validation", "basis": "structured.validation"})
    fields = _numeric_fields(error, signals, issues)
    response_reason = _get(error, "response_failure_reason", issues)
    if type(response_reason) is str and response_reason in {
        "json_invalid",
        "schema_invalid",
        "source_validation",
        "output_incomplete",
        "output_budget",
        "model_incomplete",
        "condition_incomplete",
        "cached_incomplete",
    }:
        fields["response_failure_reason"] = response_reason
    for key in ("request_id", "service_request_id", "provider_call_id"):
        identifier_value = _safe_id(_get(error, key, issues))
        if identifier_value:
            fields[key] = identifier_value
    code = _known_code(_enum_value(_get(error, "code", issues)))
    if code is not None:
        codes.append(code)
        category = (_CODE_CATEGORIES | _PROVIDER_CODES).get(code)
        if category:
            signals.append({"category": category, "basis": "structured.code"})
    if "schannel_status" in fields:
        codes.extend((fields["schannel_status"], fields["schannel_hresult"]))
    # OpenSSL exposes numeric verify_code plus textual verify_message/reason. Only the
    # same finite technical grammar is used for these fields, never arbitrary strings.
    tls_details = {}
    if isinstance(error, ssl.SSLError):
        for key in ("reason", "verify_message"):
            value = _get(error, key, issues)
            if type(value) is str:
                detail, detail_signals, detail_codes, _ = _message_data(value)
                tls_details[key] = detail
                signals.extend(detail_signals)
                codes.extend(detail_codes)
    node = {
        "error_id": identifier,
        "type": name,
        "source": _source(error),
        "technical_message": presentation,
        "categories": sorted({s["category"] for s in signals}) or ["unclassified"],
        "classification_signals": signals,
        "codes": sorted(set(codes)),
        "stack": _stack(error),
        "fields": {**message_fields, **fields},
        "field_inventory": {
            "type": _field_state(original_name, name == original_name),
            "message": _field_state(
                message,
                bool(presentation["text"]),
                partial=bool(presentation["text"]) and presentation["redacted"],
                unavailable="message_unavailable" in issues,
            ),
        },
    }
    if validation_details is not None:
        node["validation"] = validation_details
        node["field_inventory"]["validation_details"] = (
            "sanitized_retained" if validation_details["complete"] else "partially_retained"
        )
        node["field_inventory"]["message"] = "removed_for_privacy"
        node["field_inventory"]["validation_input"] = "not_requested_for_privacy"
        node["field_inventory"]["validation_context"] = "not_requested_for_privacy"
    for key in (
        "code",
        "errno",
        "winerror",
        "status_code",
        "exit_code",
        "returncode",
        "verify_code",
        "hresult",
        "request_id",
        "service_request_id",
        "provider_call_id",
    ):
        raw, unavailable = _inspect_field(error, key)
        node["field_inventory"][key] = _field_state(
            raw, key in fields or (key == "code" and code is not None), unavailable=unavailable
        )
    if original_name == "JsonRpcError":
        raw_data, unavailable = _inspect_field(error, "data")
        details = _nested_error_details(raw_data)
        node["field_inventory"]["data"] = _field_state(
            raw_data,
            bool(details),
            partial=bool(details),
            unavailable=unavailable,
            excluded=raw_data is not None and not isinstance(raw_data, dict),
        )
        if details:
            node["nested_error_details"] = details
            for detail in details:
                nested = detail["fields"]
                if type(nested.get("code")) is str:
                    codes.append(nested["code"])
                nested_message = nested.get("message", {}).get("text")
                _, nested_signals, nested_codes, _ = _message_data(nested_message)
                codes.extend(nested_codes)
                signals.extend(
                    {**signal, "basis": "nested." + detail["path"] + ".message"}
                    for signal in nested_signals
                )
                if "status_code" in nested and (
                    category := _status_category(nested["status_code"])
                ):
                    signals.append(
                        {"category": category, "basis": "nested." + detail["path"] + ".status_code"}
                    )
            node["codes"] = sorted(set(codes))
            node["categories"] = sorted({signal["category"] for signal in signals}) or [
                "unclassified"
            ]
    if name != original_name:
        node["type_name_redacted"] = True
    if tls_details:
        node["tls"] = tls_details
    if issues:
        node["extraction_incomplete"] = True
        node["issues"] = sorted(issues)
    return node


def _nested_error_details(value):
    """Only known error-envelope fields; bounded, cycle-safe and content-free."""
    queue, seen, result = deque([(value, "data", 0)]), set(), []
    while queue and len(result) < 8:
        current, path, depth = queue.popleft()
        if not isinstance(current, dict) or id(current) in seen:
            continue
        seen.add(id(current))
        fields, inventory = {}, {}
        for key, aliases in (
            ("type", ("type", "error_type", "errorType", "name")),
            ("code", ("code", "error_code", "errorCode")),
            ("message", ("message", "error_message", "errorMessage", "reason")),
            ("status_code", ("status_code", "statusCode")),
        ):
            raw = next(
                (current[alias] for alias in aliases if current.get(alias) is not None), None
            )
            safe = None
            if key == "message":
                safe = technical_message(raw)
                if safe["text"]:
                    fields[key] = safe
            elif key == "status_code":
                if type(raw) is int and 100 <= raw <= 599:
                    safe = fields[key] = raw
            elif key == "code" and type(raw) is int and -(2**31) <= raw < 2**32:
                safe = fields[key] = raw
            else:
                safe = _known_code(raw) if key == "code" else safe_technical_identifier(raw)
                if safe is not None:
                    fields[key] = safe
            inventory[key] = _field_state(
                raw, key in fields, partial=key == "message" and key in fields and safe["redacted"]
            )
        result.append({"path": path, "fields": fields, "field_inventory": inventory})
        if depth < 3:
            for key in ("error", "cause", "inner_error", "innerError", "details", "data"):
                if isinstance(current.get(key), dict):
                    queue.append((current[key], path + "." + key, depth + 1))
    return result


def error_evidence(error, *, identify=None):
    """Capture both Python links and ExceptionGroup members with bounded identity.

    ``identify`` may return a UUID per exception object for the current run. It must
    use object identity, not message/category equality: equal parallel failures are
    independent incidents. With no callback IDs are scoped to this capture.
    """
    if not isinstance(error, BaseException):
        return {
            "types": [],
            "categories": ["unclassified"],
            "codes": [],
            "stack": [],
            "nodes": [],
            "edges": [],
            "extraction_incomplete": True,
        }
    identities, nodes, edges, queue = {}, [], [], deque()
    omitted = 0

    def register(item, depth):
        nonlocal omitted
        existing = identities.get(id(item))
        if existing:
            return existing
        if len(identities) >= MAX_NODES or depth > MAX_DEPTH:
            omitted += 1
            return None
        try:
            identifier = _opaque_id(identify(item)) if identify is not None else None
        except Exception:
            identifier = None
        identifier = identifier or str(uuid4())
        # A faulty caller callback must not merge distinct concurrent errors.
        if identifier in identities.values():
            identifier = str(uuid4())
        identities[id(item)] = identifier
        queue.append((item, identifier, depth))
        return identifier

    root_id = register(error, 0)
    while queue:
        current, identifier, depth = queue.popleft()
        try:
            nodes.append(_exception_node(current, identifier))
        except Exception:
            nodes.append(
                {
                    "error_id": identifier,
                    "type": "Exception",
                    "source": {"kind": "python_exception", "origin": "other"},
                    "categories": ["unclassified"],
                    "codes": [],
                    "stack": [],
                    "extraction_incomplete": True,
                }
            )
        relations = []
        if current.__cause__ is not None:
            relations.append((current.__cause__, {"kind": "cause"}))
        if current.__context__ is not None:
            relations.append(
                (
                    current.__context__,
                    {"kind": "context", "suppressed": bool(current.__suppress_context__)},
                )
            )
        if isinstance(current, BaseExceptionGroup):
            for index, child in enumerate(current.exceptions[:MAX_NODES]):
                relations.append((child, {"kind": "group_member", "index": index}))
            omitted += max(0, len(current.exceptions) - MAX_NODES)
        for child, attributes in relations:
            if len(edges) >= MAX_EDGES:
                omitted += 1
                continue
            child_id = register(child, depth + 1)
            if child_id:
                edges.append({"from": identifier, "to": child_id, **attributes})
    categories = sorted({category for node in nodes for category in node["categories"]})
    if len(categories) > 1:
        categories = [category for category in categories if category != "unclassified"]
    result = {
        "error_id": root_id,
        "root_error_id": root_id,
        "source": {"kind": "python_exception"},
        "types": [node["type"] for node in nodes],
        "categories": categories,
        "codes": sorted({code for node in nodes for code in node["codes"]}),
        "stack": [frame for node in nodes for frame in node["stack"]][-12:],
        "technical_message": nodes[0].get("technical_message"),
        "nodes": nodes,
        "edges": edges,
        "truncated": bool(omitted),
        "omitted_relations": omitted,
    }
    # Compatibility scalars describe the raised root only; inner nodes retain their
    # own status/errno/request values rather than silently overwriting the wrapper.
    result.update(nodes[0].get("fields", {}))
    if any(node.get("extraction_incomplete") for node in nodes):
        result["extraction_incomplete"] = True
    return result


def sdk_error_evidence(data, *, error_id=None, event_name="session.error"):
    """Capture the public SessionErrorData schema without serializing its object.

    Supports its Python snake_case attributes and wire-format camelCase dictionary.
    Unknown fields, headers, bodies and prompts are never traversed or copied.
    Stack strings pass only through technical reconstruction, never raw export.
    """
    issues, inspected, unavailable_fields = set(), {}, set()
    model_failure = event_name == "model.call_failure"

    def read(name, wire=None):
        value, unavailable = _inspect_field(data, name, wire)
        inspected[name] = value
        if unavailable:
            unavailable_fields.add(name)
            issues.add("field_unavailable")
        return value

    raw_type = read("error_type", "errorType")
    known_type = (
        raw_type
        if type(raw_type) is str and raw_type in _SDK_ERROR_TYPES
        else safe_technical_identifier(raw_type) or "other"
    )
    validation = known_type == "validation_error"
    message_key = "error_message" if model_failure else "message"
    message, signals, codes, message_fields = _message_data(
        read(message_key, "errorMessage" if model_failure else None), validation=validation
    )
    if validation:
        message["reason"] = "validation_input_not_inspected"
    category = _SDK_ERROR_TYPES.get(known_type)
    if category:
        signals.append({"category": category, "basis": "sdk.error_type"})
    fields = {"error_type": known_type}
    if known_type == "other" and raw_type is not None:
        fields["error_type_redacted"] = True
    raw_code = read("error_code", "errorCode")
    code = _known_code(raw_code)
    if code is not None:
        fields["error_code"] = code
        codes.append(code)
        category = (_CODE_CATEGORIES | _PROVIDER_CODES).get(code)
        if category:
            signals.append({"category": category, "basis": "sdk.error_code"})
    elif raw_code is not None:
        fields["error_code_redacted"] = True
    status = read("status_code", "statusCode")
    if type(status) is int and 100 <= status <= 599:
        fields["status_code"] = status
        category = _status_category(status)
        if category:
            signals.append({"category": category, "basis": "sdk.status_code"})
    for key, wire in (
        ("service_request_id", "serviceRequestId"),
        ("provider_call_id", "providerCallId"),
        ("api_call_id", "apiCallId"),
    ):
        value = _safe_id(read(key, wire))
        if value:
            fields[key] = value
    switch = read("eligible_for_auto_switch", "eligibleForAutoSwitch")
    if type(switch) is bool:
        fields["eligible_for_auto_switch"] = switch
    remediation = read("remediation")
    if type(remediation) is str and remediation in _REMEDIATIONS:
        fields["remediation"] = remediation
    endpoint = _endpoint(read("url"))
    if endpoint is not None:
        fields["endpoint"] = endpoint
        if endpoint.get("service_host"):
            fields["service_host"] = endpoint["service_host"]
    for key, wire, allowed in (
        ("failure_kind", "failureKind", {"api", "transport"}),
        ("transport", None, {"http", "websocket"}),
        ("source", None, {"top_level", "subagent", "mcp_sampling"}),
        (
            "api_endpoint",
            "apiEndpoint",
            {"/chat/completions", "/v1/messages", "/responses", "ws:/responses"},
        ),
        ("bad_request_kind", "badRequestKind", {"bodyless", "structured_error"}),
    ):
        value = read(key, wire)
        if type(value) is str and value in allowed:
            fields["model_call_source" if key == "source" else key] = value
    # SDK stack strings are not Python tracebacks. Retain only reconstructed
    # technical context, never their paths, arbitrary frames or raw text.
    raw_stack = read("stack")
    stack_detail = technical_message(raw_stack)
    if stack_detail["text"]:
        fields["stack_technical_detail"] = stack_detail
    inventory = {}
    for key, value in inspected.items():
        kept = key in fields or (key == "source" and "model_call_source" in fields)
        partial = False
        if key == "error_type":
            kept = known_type != "other"
        elif key == message_key:
            kept, partial = bool(message["text"]), bool(message["text"]) and message["redacted"]
        elif key == "url":
            kept = bool(endpoint and (endpoint.get("protocol") or endpoint.get("service_host")))
            partial = kept
        elif key == "stack":
            kept, partial = bool(stack_detail["text"]), bool(stack_detail["text"])
        inventory[key] = _field_state(
            value, kept, partial=partial, unavailable=key in unavailable_fields
        )
    schema_fields = {
        "error_type",
        "error_code",
        "provider_call_id",
        "service_request_id",
        "status_code",
        *(
            {
                "error_message",
                "api_call_id",
                "failure_kind",
                "transport",
                "source",
                "api_endpoint",
                "bad_request_kind",
            }
            if model_failure
            else {"message", "eligible_for_auto_switch", "remediation", "stack", "url"}
        ),
    }
    for key in inventory.keys() - schema_fields:
        if inspected.get(key) is None and key not in unavailable_fields:
            inventory[key] = "not_in_source_schema"
    # Presence of these fields is diagnostic metadata only. Their contents are
    # never read, including strings which happen to look like technical errors.
    if isinstance(data, dict):
        for key in ("prompt", "content", "response", "body", "headers", "authorization"):
            if key in data:
                inventory[key] = "removed_for_privacy"
    # Typed SDK parsing already discarded unknown wire members; do not falsely
    # claim that absence here proves absence inside the runtime or HTTP stack.
    for key in (
        "cause",
        "inner_error",
        "connect_timeout",
        "read_timeout",
        "retry_attempt",
        "backoff",
        "proxy",
    ):
        inventory[key] = (
            "not_in_source_schema"
            if not isinstance(data, dict) or key not in data
            else "not_captured"
        )
    identifier = _opaque_id(error_id) or str(uuid4())
    node = {
        "error_id": identifier,
        "type": "ModelCallFailureData" if model_failure else "SessionErrorData",
        "source": {
            "kind": "sdk_event",
            "event": event_name,
            "origin": "copilot_sdk",
            "visibility": "typed_sdk_event",
            "pre_sdk_field_loss": "unknown",
        },
        "technical_message": message,
        "fields": {**message_fields, **fields},
        "categories": sorted({signal["category"] for signal in signals}) or ["unclassified"],
        "classification_signals": signals,
        "codes": sorted(set(codes)),
        "stack": [],
        "field_inventory": inventory,
    }
    result = {
        "error_id": identifier,
        "root_error_id": identifier,
        "source": node["source"],
        "types": [node["type"]],
        "categories": node["categories"],
        "codes": node["codes"],
        "stack": [],
        "technical_message": message,
        "nodes": [node],
        "edges": [],
        "truncated": message["truncated"],
        "field_inventory": inventory,
        **node["fields"],
    }
    if issues:
        node["extraction_incomplete"] = result["extraction_incomplete"] = True
    return result
