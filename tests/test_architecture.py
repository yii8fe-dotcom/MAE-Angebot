"""Architecture guard for the app package; see docs/ARCHITECTURE-PLAN.md.

Import cycles that already exist are listed in KNOWN_CYCLES. They may only shrink:
a new cycle fails, and so does a listed cycle that changed, so the list stays exact.
Imports inside functions count too, since they only hide a cycle from Python.
"""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

KNOWN_CYCLES: set[frozenset[str]] = {
    # Diagnostics reach live activity, which reaches the Copilot adapter and back.
    frozenset(
        {
            "app.connection_trace",
            "app.copilot_adapter",
            "app.copilot_models",
            "app.diagnostics",
            "app.live_activity",
            "app.model_transport",
            "app.processing_issues",
            "app.retrieval",
            "app.structured_tasks",
            "app.system_proxy",
            "app.work_pool",
        }
    ),
    # Pipeline stages import private helpers back from evidence_pipeline.
    frozenset(
        {
            "app.catalogue_comparison",
            "app.claim_pipeline",
            "app.comparison_resolution",
            "app.conditions",
            "app.criterion_evidence",
            "app.document_structure",
            "app.evidence_pipeline",
            "app.offer_parts",
            "app.positive_safety",
        }
    ),
    # Support tools start the desktop runtime, which starts the server and its routes.
    frozenset(
        {
            "app.connection_test",
            "app.desktop",
            "app.desktop_runtime",
            "app.job_diagnosis",
            "app.main",
            "app.provider_probe",
            "app.routes.analysis",
            "app.routes.connection",
        }
    ),
    frozenset({"app.documents", "app.pdf_assets"}),
}


def module_name(path: Path) -> str:
    parts = path.relative_to(APP.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def import_graph() -> dict[str, set[str]]:
    files = {module_name(path): path for path in APP.rglob("*.py")}
    graph = {}
    for name, path in files.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        targets = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                targets |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base = ".".join(package.split(".")[: len(package.split(".")) - node.level + 1])
                    base = f"{base}.{node.module}" if node.module else base
                else:
                    base = node.module or ""
                targets.add(base)
                targets |= {f"{base}.{alias.name}" for alias in node.names}
        graph[name] = {target for target in targets if target in files and target != name}
    return graph


def cycles(graph: dict[str, set[str]]) -> set[frozenset[str]]:
    """Strongly connected components with more than one module."""
    reach = {}
    for start in graph:
        seen, stack = set(), [start]
        while stack:
            for target in graph[stack.pop()]:
                if target not in seen:
                    seen.add(target)
                    stack.append(target)
        reach[start] = seen
    components = {
        frozenset({start} | {other for other in reach[start] if start in reach[other]})
        for start in graph
    }
    return {component for component in components if len(component) > 1}


def describe(found) -> str:
    return "\n".join(sorted(", ".join(sorted(component)) for component in found))


def test_no_new_import_cycles():
    new = {
        component
        for component in cycles(import_graph())
        if not any(component <= known for known in KNOWN_CYCLES)
    }
    assert not new, f"New import cycles in app:\n{describe(new)}"


def test_known_cycles_are_exact():
    stale = KNOWN_CYCLES - cycles(import_graph())
    assert not stale, (
        "These listed cycles shrank or disappeared; update KNOWN_CYCLES to the current "
        f"cycles so they cannot grow back:\n{describe(stale)}"
    )
