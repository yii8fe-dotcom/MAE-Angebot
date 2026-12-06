"""Privacy-safe details of a rejected model response: which rule failed where, never the content.

Locations are mapped onto the response schema of the application's own models; values,
quotes and free text of the response are never kept."""

# These boundaries must tolerate arbitrary third-party exception/property behavior.
# ruff: noqa: BLE001

import re
import sys
from typing import get_args

from pydantic import ValidationError
from pydantic_core import ErrorType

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
